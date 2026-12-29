"""Build and atomically publish a roadmap snapshot from read-only sources."""

from collections import Counter
from datetime import UTC, datetime

from .actions import prebatch, rank
from .github_client import IncompleteReadError, key_from_node, require
from .graph import (
    KIND_INPUTS,
    baseline_eligible,
    build_graph,
    effective,
    ensure_serializable,
    failed_graph,
    hygiene_metadata,
    pr_stacks,
    valid_history_parts,
    valid_time,
    with_history,
)
from .pr_hygiene import (
    hygiene_degradation_reasons,
    isoformat,
    nanoseconds,
    read_snapshot,
    timestamp,
)
from .qa import read_qa
from .register import read_register
from .state_guard import HISTORY_FILE, UnsafeStatePathError

SNAPSHOT = "roadmap-state.json"
SCHEMA_VERSION = 2
GRAPH_HISTORY = "graph-history"
ACTION_COUNTS = ("actions_p0", "actions_p1", "actions_p2")
GRAPH_COUNTS = {"register_available": False, "graph_epics": 0, "graph_prs": 0, "graph_linked_prs": 0,
                "gates_overdue": 0}
DAY_INPUTS = ("roadmap", "decisions", "questions", "expectations", "github")
DAY_NODE_MAP = {"decide": "decisions", "answer": "questions", "deliver": "expectations",
                **dict.fromkeys(("review", "author-fix", "land"), "prs")}


class StaleSyncWriteError(ValueError):
    """The state already contains an equally recent or newer sync."""


def pr_key(identity):
    return f"{identity[0]}#{identity[1]}"


def validate_pr(pr, repo):
    identity = key_from_node(pr)
    require(identity[0] == repo and all(isinstance(pr.get(key), str) for key in ("title", "baseRefName"))
            and type(pr.get("isDraft")) is bool and isinstance(pr.get("closing_issues"), list)
            and "headRefName" in pr and (pr["headRefName"] is None or isinstance(pr["headRefName"], str))
            and type(pr.get("isCrossRepository")) is bool and all(key in pr for key in ("milestone", "author")),
            f"Incomplete PR read for {pr_key(identity)}")
    milestone, author = pr["milestone"], pr["author"]
    require(milestone is None or (isinstance(milestone, dict) and isinstance(milestone.get("title"), str)),
            f"Incomplete PR milestone for {pr_key(identity)}")
    require(author is None or (isinstance(author, dict) and isinstance(author.get("login"), str)),
            f"Incomplete PR author for {pr_key(identity)}")
    for issue in pr["closing_issues"]:
        key_from_node(issue)
    return identity


def missing_hygiene(config, lookups):
    total = len(lookups)
    missing = sum(error == "missing_from_pr_hygiene" for _, error in lookups.values())
    max_count = config.pr_hygiene.get("max_missing_prs_abs", 10)
    max_pct = config.pr_hygiene.get("max_missing_prs_pct", 10.0)
    return {"missing_prs_count": missing,
            "missing_prs_exceeded": missing > max_count or (total > 0 and 100 * missing / total > max_pct)}


def hygiene_diagnosis(config, hygiene, snapshot, now):
    """Why PR Hygiene could not be used and how old it is, so unknown PRs are not mistaken for missing rows."""
    usable = not hygiene_degradation_reasons(snapshot, include_github=False)
    metadata = hygiene_metadata(config, hygiene, usable, now)
    code, oldest = metadata["code"], metadata["oldest_at"]
    if not hygiene.available and code not in ("expired", "mixed"):
        # A feed that was not read marks every repository stale as well.
        code = "unavailable"
    elif code == "unavailable":
        code = "missing_prs"
    age = None if oldest is None else max(0, (nanoseconds(isoformat(now)) - nanoseconds(oldest)) // (60 * 10**9))
    return {"pr_hygiene_code": code, "pr_hygiene_age_minutes": age}


def read_saved_snapshot(state, path):
    try:
        value = state.read_json(path)
    except UnsafeStatePathError:
        raise
    except (FileNotFoundError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def snapshot_time(snapshot):
    try:
        return timestamp(snapshot.get("generated_at")) if snapshot is not None else None
    except ValueError:
        return None


def graph_section(config, live_prs, hygiene, snapshot, now):
    try:
        register = read_register(config.decisions, now=now)
        graph = build_graph(config, register, live_prs, hygiene, snapshot, now)
        rank(effective(graph, now))
        ensure_serializable(graph)
    except Exception:
        return failed_graph(config, now, "graph_invalid")
    return graph


def graph_counts(graph, now):
    if graph["error"] is not None:
        return GRAPH_COUNTS | dict.fromkeys(ACTION_COUNTS, 0)
    graph = effective(graph, now)
    totals = Counter(row.cls for row in rank(graph))
    return {**{key: totals[cls] for cls, key in enumerate(ACTION_COUNTS)},
            "register_available": graph["coverage"]["roadmap"] and graph["coverage"]["decisions"],
            "gates_overdue": sum(gate["state"] == "overdue" for gate in graph["gates"].values()
                                 if gate["active"] and gate["blocking"]),
            "graph_epics": len(graph["epics"]), "graph_prs": len(graph["prs"]),
            "graph_linked_prs": sum(pr["open"] is True and pr["in_release"] is True and bool(pr["epics"])
                                    for pr in graph["prs"].values())}


def incomplete_action(graph, kind, target):
    if kind == "re-date":
        return graph["gates"].get(target.removeprefix("gate:"), {}).get("state") == "uncertain"
    if kind in DAY_NODE_MAP:
        node = graph[DAY_NODE_MAP[kind]].get(target)
        return (node is not None and node.get("open", True) is True
                and any(not graph["epics"][key]["complete"] for key in node["epics"]))
    return False


def merge_action_days(graph, history, now):
    today, release = graph["today"], graph["release"]["id"]
    parts = {}
    for day, entry in history.items():
        days = valid_history_parts(entry, day, graph["team"], now).get("days")
        if days is not None and days["release"] == release:
            parts[day] = days["values"]
    before_today = max((day for day in parts if day < today), default=None)
    # Count from the prior day, but preserve the newest information during an outage.
    prior = parts.get(before_today, {})
    latest = parts.get(today, prior)
    graph = effective(graph, now)
    coverage = graph["coverage"]
    if graph["error"] is not None or not all(coverage[key] for key in DAY_INPUTS):
        return dict(latest)

    counting = {kind for kind, inputs in KIND_INPUTS.items() if "hygiene" not in inputs or coverage["hygiene"]}
    values = {}
    for identifier, value in latest.items():
        kind, _, target = identifier.partition(":")
        if kind not in counting or incomplete_action(graph, kind, target):
            values[identifier] = value

    for row in prebatch(graph):
        if row.cls < 2 and row.kind in counting:
            values[row.action_id] = prior.get(row.action_id, 0) + 1
    return values


def read_graph_history(state, graph, previous, now, warnings):
    history = {}
    read_failed = False
    try:
        names = state.list_dir(GRAPH_HISTORY)
    except (OSError, UnsafeStatePathError):
        warnings.append("graph_history_failed")
        names = []
        read_failed = True
    for name in names:
        if HISTORY_FILE.fullmatch(name):
            try:
                history[name[:-5]] = state.read_json(f"{GRAPH_HISTORY}/{name}")
            except (OSError, UnsafeStatePathError):
                if "graph_history_failed" not in warnings:
                    warnings.append("graph_history_failed")
                read_failed |= name[:-5] == graph["today"]
            except (ValueError, RecursionError):
                continue
    graph = with_history(graph, history)
    prior = (previous or {}).get("graph")
    if isinstance(prior, dict) and prior.get("team") == graph["team"] and isinstance(prior.get("register"), dict):
        last_ok = prior["register"].get("last_ok_at")
        stamp = valid_time(last_ok)
        if stamp is not None and stamp <= (now, "000"):
            current = valid_time(graph["register"]["last_ok_at"])
            if current is None or stamp > current:
                graph["register"]["last_ok_at"] = last_ok
    kept = valid_history_parts(history.get(graph["today"]), graph["today"], graph["team"], now)
    graph["action_days"] = merge_action_days(graph, history, now)
    return graph, kept, read_failed


def write_graph_history(state, graph, kept, warnings):
    entry = {"schema_version": 1, "team": graph["team"], "date": graph["today"], **kept}
    if graph["coverage"]["roadmap"] and graph["register"]["last_ok_at"] is not None:
        entry["last_ok_at"] = graph["register"]["last_ok_at"]
    if baseline_eligible(graph):
        entry["baseline"] = {"generated_at": graph["generated_at"], "graph": graph}
    entry["days"] = {"generated_at": graph["generated_at"], "release": graph["release"]["id"],
                     "values": graph["action_days"]}
    try:
        state.write_json(f"{GRAPH_HISTORY}/{graph['today']}.json", entry)
        state.prune_history(keep=30, subdir=GRAPH_HISTORY)
    except (OSError, UnsafeStatePathError, ValueError, RecursionError):
        if "graph_history_failed" not in warnings:
            warnings.append("graph_history_failed")


def sync_order(snapshot):
    """When a snapshot's sync began, which orders overlapping syncs by how recent their reads are."""
    if snapshot is None:
        return None
    # A snapshot without `sync_started_at` was stamped when its sync began.
    return snapshot_time({"generated_at": snapshot.get("sync_started_at", snapshot.get("generated_at"))})


def publish_snapshot(state, snapshot, warnings):
    now = snapshot_time(snapshot)
    previous = read_saved_snapshot(state, SNAPSHOT)
    previous_start = sync_order(previous)
    if previous_start is not None and previous_start >= sync_order(snapshot):
        raise StaleSyncWriteError("A newer or equally recent roadmap snapshot already exists")
    graph, kept, read_failed = read_graph_history(state, snapshot["graph"], previous, now[0], warnings)
    snapshot["graph"] = graph
    state.write_json(SNAPSHOT, snapshot)
    # A transient read failure can hide healthy parts of today's archive.
    if not read_failed:
        write_graph_history(state, graph, kept, warnings)


def sync(config, state, client, *, hygiene_reader=read_snapshot, now=None):
    state.validate()
    started_at = now or datetime.now(UTC)
    warnings, github_errors, live_prs = [], {}, {}
    for repo in config.repos:
        try:
            collected = {}
            for pr in client.open_prs(repo):
                identity = validate_pr(pr, repo)
                require(identity not in collected, f"Duplicate GitHub PR: {pr_key(identity)}")
                collected[identity] = pr
            live_prs.update(collected)
        except IncompleteReadError as exc:
            github_errors[repo] = str(exc)

    hygiene = hygiene_reader(config.pr_hygiene, config.repos, now=now)
    qa_settings = config.releases[config.active_release].get("qa")
    qa = read_qa(qa_settings, config.active_release) if qa_settings else None
    # Stamped after the reads: PR Hygiene may publish while GitHub is being read,
    # and an input newer than the snapshot would be masked as out of date.
    collected_at = now or datetime.now(UTC)
    hygiene.expire(collected_at, config.pr_hygiene["max_snapshot_age_hours"])
    lookups = {identity: hygiene.lookup(identity) for identity in live_prs}
    in_release, _ = pr_stacks(live_prs, config.releases[config.active_release])
    totals = {"open_prs": len(live_prs), "unknown_prs": sum(row is None for row, _ in lookups.values()),
              "release_prs": len(in_release), "release_prs_linked": 0}
    snapshot = {
        "schema_version": SCHEMA_VERSION, "team": config.team, "active_release": config.active_release,
        "generated_at": isoformat(collected_at), "sync_started_at": isoformat(started_at),
        "pr_hygiene": hygiene.metadata() | {"dashboard_url": config.pr_hygiene["dashboard_url"]}
        | missing_hygiene(config, lookups),
        "github_read_errors": github_errors, "totals": totals,
    }
    if qa is not None:
        snapshot["qa"] = qa
    snapshot["graph"] = graph_section(config, live_prs, hygiene, snapshot, collected_at)
    totals["release_prs_linked"] = sum(
        pr["open"] is True and pr["in_release"] is True and bool(pr["epics"])
        for pr in snapshot["graph"]["prs"].values()
    )
    with state.lock("sync.lock"):
        publish_snapshot(state, snapshot, warnings)

    counts = graph_counts(snapshot["graph"], collected_at)
    partial = (bool(hygiene_degradation_reasons(snapshot)) or snapshot["graph"]["error"] is not None
               or (config.decisions.get("enabled") is True and not counts["register_available"]))
    return {"team": config.team, "status": "partial" if partial else "complete",
            "github_read_errors": github_errors, "pr_hygiene": snapshot["pr_hygiene"],
            **hygiene_diagnosis(config, hygiene, snapshot, collected_at),
            **totals, **counts, "warnings": warnings}
