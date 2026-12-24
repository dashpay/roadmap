
"""Build the deterministic roadmap snapshot and plan bot-owned summary updates."""

import re
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta

from .actions import prebatch, rank
from .bootstrap import (
    FIELD,
    SELECT,
    actual_name,
    check_field,
    named_fields,
    project_issue_items,
    verified_epics,
)
from .config import REPO_PATTERN
from .decisions import (
    HIGH_SEVERITY_LEVELS,
    active_epic,
    read_decisions,
    scope_decisions,
    status_category,
)
from .github_client import IncompleteReadError, key_from_node, require
from .graph import (
    KIND_INPUTS,
    baseline_eligible,
    build_graph,
    effective,
    ensure_serializable,
    failed_graph,
    valid_history_parts,
    valid_time,
    with_history,
)
from .pr_hygiene import hygiene_degradation_reasons, isoformat, read_snapshot, timestamp
from .register import read_register
from .state_guard import HISTORY_FILE, UnsafeStatePathError

TRAILER = re.compile(r"^[ \t]*Roadmap:[ \t]*([a-z0-9._/-]+)[ \t]*\r?$",
                     re.IGNORECASE | re.MULTILINE | re.ASCII)
REFERENCE = re.compile(
    rf"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?|part[ \t]+of|refs?)[ \t]+"
    rf"(?:(?P<repo>{REPO_PATTERN}))?#(?P<number>[1-9][0-9]{{0,18}})(?![A-Za-z0-9_/])",
    re.IGNORECASE | re.ASCII,
)
LATE = {"late", "very-late"}
SNAPSHOT = "roadmap-state.json"
GRAPH_HISTORY = "graph-history"
ACTION_COUNTS = ("actions_p0", "actions_p1", "actions_p2")
GRAPH_COUNTS = {"register_available": False, "graph_epics": 0, "graph_prs": 0, "graph_linked_prs": 0}
DAY_INPUTS = ("roadmap", "decisions", "questions", "expectations", "github")
DAY_NODE_MAP = {"decide": "decisions", "answer": "questions", "deliver": "expectations",
                **dict.fromkeys(("review", "author-fix", "land"), "prs")}
FINISHED = {"done", "ignored"}


class StaleSyncWriteError(ValueError):
    """The state already contains an equally recent or newer sync."""


def pr_key(identity):
    return f"{identity[0]}#{identity[1]}"


def pull_url(identity):
    return f"https://github.com/{identity[0]}/pull/{identity[1]}"


def issue_url(identity):
    return f"https://github.com/{identity[0]}/issues/{identity[1]}"


def issue_links(client, epics):
    links = defaultdict(set)
    cache = {}
    for key, issue in epics.items():
        pending = [issue]
        visited = set()
        while pending:
            related = pending.pop()
            node_id = related["id"]
            if node_id in visited:
                continue
            visited.add(node_id)
            links[key_from_node(related)].add(key)
            if node_id not in cache:
                cache[node_id] = client.subissues(node_id)
            pending.extend(cache[node_id])
    return links


def epic_keys(config, pr, identity, issue_epics):
    body = pr["body"]
    trailers = {match.lower() for match in TRAILER.findall(body)} & config.epics.keys()
    if trailers:
        return sorted(trailers)
    references = {key_from_node(issue) for issue in pr["closing_issues"]}
    references.update(((match["repo"] or identity[0]).lower(), int(match["number"]))
                      for match in REFERENCE.finditer(body))
    linked = set().union(*(issue_epics.get(reference, set()) for reference in references))
    if linked:
        return sorted(linked)
    override = config.pr_overrides.get(identity)
    return [override] if override is not None else []


def is_in_scope(config, repo, pr):
    settings = config.repos[repo]
    milestone = (pr["milestone"] or {}).get("title", "")
    return (pr["baseRefName"] in settings["tracked_branches"]
            or milestone == config.releases[config.active_release]["milestone"]
            or any(milestone.startswith(prefix) for prefix in settings["milestone_prefixes"]))


def pull_state(pr, identity, hygiene):
    row, error = hygiene.lookup(identity)
    data = row or {}
    late, asks = data.get("lateness"), data.get("asks", [])
    blockers, objectors = data.get("blockers", []), data.get("objectors", [])
    attention = late in LATE or blockers or asks or objectors
    result = {
        "key": pr_key(identity), "repo": identity[0], "number": identity[1], "title": pr["title"],
        "url": pull_url(identity), "author": (pr["author"] or {}).get("login"), "draft": pr["isDraft"],
        "hygiene_status": "unknown" if error else "needs_attention" if attention else "clean",
        "stage": data.get("stage"), "engine_state": data.get("engine_state"), "lateness": late,
        "asks": asks, "objectors": objectors, "blockers": blockers, "next_action": data.get("next_action"),
        "since": data.get("since"),
    }
    if error:
        result["hygiene_error"] = error
    return result


def validate_pr(pr, repo):
    identity = key_from_node(pr)
    require(identity[0] == repo and all(isinstance(pr.get(key), str) for key in ("title", "body", "baseRefName"))
            and type(pr.get("isDraft")) is bool and isinstance(pr.get("closing_issues"), list)
            and all(key in pr for key in ("milestone", "author", "mergeable", "reviewDecision")),
            f"Incomplete PR read for {pr_key(identity)}")
    milestone, author = pr["milestone"], pr["author"]
    require(milestone is None or (isinstance(milestone, dict) and isinstance(milestone.get("title"), str)),
            f"Incomplete PR milestone for {pr_key(identity)}")
    require(author is None or (isinstance(author, dict) and isinstance(author.get("login"), str)),
            f"Incomplete PR author for {pr_key(identity)}")
    for issue in pr["closing_issues"]:
        key_from_node(issue)
    return identity


def field_value(item, alias, kind, value):
    require(alias in item, f"Project item is missing field lookup: {alias}")
    entry = item[alias]
    if entry is None:
        return None
    require(isinstance(entry, dict) and entry.get("__typename") == kind
            and isinstance(entry.get(value), str), f"Invalid Project item field value: {alias}")
    return entry[value]


def epic_state(epic, issue, item, prs):
    def value(alias):
        return field_value(item, alias, "ProjectV2ItemFieldSingleSelectValue", "name") if item is not None else None

    return {
        "key": epic["key"], "issue_number": issue["number"] if issue else None,
        "issue_url": issue_url(key_from_node(issue)) if issue else None,
        "project_item_id": item["id"] if item else None,
        "title": issue["title"] if issue else epic["title"], "release": epic["release"],
        "gate": value("gate") if item is not None else epic["gate"], "status": value("status"),
        "health": value("health"), "owners": epic["owners"], "linked_prs": prs,
    }


def known_prs(prs):
    return [pr for pr in prs if pr["hygiene_status"] != "unknown"]


def derive_epic(epic, config, now, hard_degraded, decisions):
    prs, health = epic["linked_prs"], epic["health"]
    known = known_prs(prs)
    pending = len(prs) - len(known)
    complete = not hard_degraded and not pending
    display = not hard_degraded and (not prs or bool(known))
    finished = status_category(config, epic) in FINISHED
    target = config.gates.get(epic["gate"], {}).get("target_date")
    days = (now.date() - date.fromisoformat(target)).days if target else 0
    overdue = days > 0 and not finished
    reasons = {reason for pr in known if not pr["draft"] for reason in pr["blockers"]}
    reasons.update(pr.get("hygiene_error", "Incomplete PR Hygiene data") for pr in prs
                   if pr["hygiene_status"] == "unknown")
    if not display and not reasons:
        reasons.add("Incomplete GitHub or PR Hygiene data")
    if overdue:
        reasons.add(f"Gate overdue by {days}d (target {target})")

    late = sum(pr["lateness"] in LATE for pr in known)
    objected = any(pr["objectors"] for pr in known)
    decision_risk = any(row["level"] in HIGH_SEVERITY_LEVELS and row["blocks_active_gate"] for row in decisions)
    if not display:
        derived, summary = "Unknown", "Unknown (incomplete PR Hygiene or GitHub data)"
    else:
        if finished:
            derived = "Blocked" if objected else "At Risk" if late else health or "On Track"
        elif health == "Blocked" or objected:
            derived = "Blocked"
        elif overdue or late or health == "At Risk" or decision_risk:
            derived = "At Risk"
        else:
            derived = "On Track"
        stages = Counter(pr["stage"] for pr in known if isinstance(pr["stage"], str) and pr["stage"])
        detail = ", ".join(f"{count} {stage}" for stage, count in sorted(stages.items()))
        noun = "PR" if len(known) == 1 else "PRs"
        summary = f"{len(known)} open {noun}, {late} late"
        if detail:
            summary += f" ({detail})"
        suffix = f", {pending} pending hygiene" if pending else ""
        summary = summary[:160 - len(suffix)] + suffix
    epic.update(
        derived_health=derived, hygiene_complete=complete, display_complete=display,
        overdue=overdue, days_overdue=days if overdue else None,
        health_stale=health == "On Track" and derived in {"At Risk", "Blocked"},
        open_decision_ids=sorted(row["id"] for row in decisions),
        pending_hygiene_prs_count=pending, pr_hygiene_summary=summary, blocked_reasons=sorted(reasons),
        changed_since_baseline=False,
        needs_attention=not finished and (overdue or derived in {"At Risk", "Blocked", "Unknown"}
                                          or bool(decisions)
                                          or any(pr["hygiene_status"] == "needs_attention" for pr in known)),
    )


def gate_states(config, epics, now, sources_complete):
    statuses = {name: category for category, names in config.status_mapping.items() for name in names}
    result = []
    for gate in config.gates.values():
        roster = [epic for epic in epics if epic["gate"] == gate["name"]]
        counts = Counter(statuses.get(epic["status"]) for epic in roster)
        total = len(roster) - counts["ignored"]
        prs = {pr["key"]: pr for epic in roster if statuses.get(epic["status"]) != "ignored"
               for pr in epic["linked_prs"]}
        stages = Counter(pr["stage"] or "unknown" for pr in prs.values())
        target = gate["target_date"]
        result.append({
            **gate, "days_to_gate": (date.fromisoformat(target) - now.date()).days if target else None,
            "epics_total": total, "epics_done": counts["done"], "epics_in_review": counts["in_review"],
            "epics_in_progress": counts["in_progress"], "epics_todo": counts["todo"],
            "completion_pct": round(100 * counts["done"] / total, 1) if total else 0,
            "open_prs_by_stage": dict(sorted(stages.items())),
            "late_prs_count": sum(pr["lateness"] in LATE for pr in prs.values()),
            "hygiene_complete": sources_complete and all(epic["hygiene_complete"] for epic in roster),
        })
    return result


def owner_states(config, epics, unmapped, hygiene, prs, hard_degraded):
    owners, display = defaultdict(list), {}
    for epic in epics:
        for login in epic["owners"]:
            owners[login.casefold()].append(epic)
            display.setdefault(login.casefold(), login)
    complete = not hard_degraded and all(hygiene.repo_available(repo) for repo in config.repos)
    limits = {repo: hygiene.repo_data.get(repo, {}).get("slot_limit") for repo in config.repos}
    known_limits = {limit for limit in limits.values() if type(limit) is int and limit > 0}
    result = []
    for login, roster in sorted(owners.items()):
        person = hygiene.people.get(login, {})
        wip = {repo.lower(): count for repo, count in person.get("wip", {}).items()
               if repo.lower() in config.repos}
        owes = {owed["pr"].lower() for owed in person.get("owes", [])
                if owed["pr"].split("#")[0].lower() in config.repos}
        authored = [pr for pr in prs if (pr["author"] or "").casefold() == login]
        lateness_complete = complete and all(
            pr["hygiene_status"] != "unknown" for pr in authored
        )
        result.append({
            "login": display[login], "owned_epics": sorted(epic["key"] for epic in roster),
            "owed_reviews_count": len(owes) if complete else None,
            "active_prs": sum(wip.values()) if complete else None,
            "slot_limit": next(iter(known_limits)) if complete and len(known_limits) == 1 else None,
            "slot_capped": any(type(limits[repo]) is int and limits[repo] > 0 and count >= limits[repo]
                               for repo, count in wip.items()) if complete else None,
            "late_prs_count": sum(pr["lateness"] in LATE for pr in authored) if lateness_complete else None,
            "unmapped_prs_authored": [pr["key"] for pr in unmapped if (pr["author"] or "").casefold() == login],
            "hygiene_available": complete,
        })
    return result


def recommendations(config, epics, owners, github_prs, previous_actions=()):
    actions = []
    known_merge_ready = {(action["epic_key"], pr_key) for action in previous_actions
                         if action["kind"] == "merge_ready" for pr_key in action["pr_keys"]}

    def add(kind, priority, summary, *, epic_key=None, pr_keys=(), actors=()):
        ordered_actors = sorted(set(actors), key=lambda actor: (actor.casefold(), actor))
        actions.append({"kind": kind, "priority": priority, "summary": summary, "epic_key": epic_key,
                        "pr_keys": list(pr_keys), "actors": ordered_actors})

    for epic in epics:
        gate = config.gates.get(epic["gate"], {})
        if (not epic["display_complete"] or epic["gate"] not in config.active_gates or not gate.get("blocking")
                or epic["status"] in config.status_mapping["ignored"]):
            continue
        for pr in known_prs(epic["linked_prs"]):
            live = github_prs.get((pr["repo"], pr["number"])) if github_prs is not None else None
            if pr["draft"]:
                continue
            merge_ready = (live["mergeable"] == "MERGEABLE"
                           and live["reviewDecision"] not in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}
                           if live is not None else (epic["key"], pr["key"]) in known_merge_ready)
            if pr["stage"] == "mergeable" and merge_ready:
                add("merge_ready", "high", f"Land {pr['key']} for {epic['title']}", epic_key=epic["key"],
                    pr_keys=[pr["key"]], actors=[pr["author"]] if pr["author"] else epic["owners"])
            if pr["lateness"] in LATE:
                actors = [*pr["objectors"], *(login for ask in pr["asks"] for login in ask["approvers"])]
                if not actors and pr["author"]:
                    actors = [pr["author"]]
                next_action = pr["next_action"] or "Follow up"
                add("late_blocking_pr", "high", f"{pr['key']} is {pr['lateness']}. {next_action}",
                    epic_key=epic["key"], pr_keys=[pr["key"]], actors=actors)
        if epic["health"] == "At Risk" and epic["status"] in config.status_mapping["todo"]:
            add("open_decision", "medium", f"Resolve {epic['title']}", epic_key=epic["key"], actors=epic["owners"])
    for owner in owners:
        if owner["slot_capped"]:
            add("slot_capped", "medium", f"{owner['login']} has reached a review slot limit", actors=[owner["login"]])
    ranks = {"high": 0, "medium": 1, "low": 2}
    return sorted(actions, key=lambda row: (ranks[row["priority"]], row["kind"], row["epic_key"] or "",
                                           row["pr_keys"], row["actors"]))



def in_scope_prs(snapshot):
    linked = {pr["key"]: pr for epic in snapshot["epics"] for pr in epic["linked_prs"]}
    return linked, {pr["key"]: pr for pr in snapshot["unmapped_prs"] if pr["key"] not in linked}


def missing_hygiene(config, snapshot):
    hygiene = snapshot["pr_hygiene"]
    linked, unmapped = in_scope_prs(snapshot)
    rows = (linked | unmapped).values()
    in_scope = sum(pr.get("hygiene_error") == "missing_from_pr_hygiene" for pr in rows)
    missing = hygiene.get("missing_prs_count")
    total = snapshot.get("totals", {}).get("open_prs")
    if type(missing) is int and type(total) is int:
        max_count = config.pr_hygiene.get("max_missing_prs_abs", 10)
        max_pct = config.pr_hygiene.get("max_missing_prs_pct", 10.0)
        hygiene["missing_prs_exceeded"] = missing > max_count or (total > 0 and 100 * missing / total > max_pct)
    hygiene["missing_prs_in_scope_count"] = in_scope


def active_pr_keys(config, snapshot, live_prs):
    active = {pr["key"] for epic in snapshot["epics"]
              if epic["release"] == config.active_release and active_epic(config, epic)
              for pr in epic["linked_prs"]}
    release = config.releases[config.active_release]
    if live_prs is not None:
        active.update(pr_key(identity) for identity, pr in live_prs.items()
                      if (pr["milestone"] or {}).get("title") == release["milestone"]
                      or pr["baseRefName"] in release.get("branches", ()))
    return active


def board_freshness(snapshot):
    linked, unmapped = in_scope_prs(snapshot)
    total = len(linked) + len(unmapped)
    epics = snapshot["epics"]
    stale = sorted(epic["key"] for epic in epics if epic["health_stale"])
    overdue = sorted(epic["key"] for epic in epics if epic["overdue"])
    return {
        "linked_in_scope_prs": len(linked), "unmapped_in_scope_prs": len(unmapped), "total_in_scope_prs": total,
        "pr_linkage_pct": round(100 * len(linked) / total, 1) if total else 0.0,
        "stale_health_epics_count": len(stale), "stale_health_epic_keys": stale,
        "overdue_epics_count": len(overdue), "overdue_epic_keys": overdue,
        "unset_status_epics_count": sum(epic["status"] is None for epic in epics),
        "pending_hygiene_prs_count": sum(pr["hygiene_status"] == "unknown" for pr in (linked | unmapped).values()),
    }


def derive_snapshot(snapshot, config, decisions_result, *, live_prs=None):
    now, _ = timestamp(snapshot["generated_at"])
    missing_hygiene(config, snapshot)
    hard_degraded = bool(hygiene_degradation_reasons(snapshot))
    epics = snapshot["epics"]
    decisions = scope_decisions(decisions_result, config, epics, active_pr_keys(config, snapshot, live_prs))
    snapshot["decisions"] = decisions
    decisions_by_epic = defaultdict(list)
    for decision in decisions["items"]:
        for key in decision["epic_keys"]:
            decisions_by_epic[key].append(decision)
    for epic in epics:
        derive_epic(epic, config, now, hard_degraded, decisions_by_epic[epic["key"]])
    errors = snapshot["github_read_errors"]
    snapshot["coverage"] = {
        "project": "project" not in errors, "epic_links": "epic_links" not in errors,
        "repos_complete": not bool(errors.keys() & config.repos.keys()),
        "hygiene_display": not hard_degraded and all(epic["display_complete"] for epic in epics),
        "decisions": decisions["available"], "decision_anchors": decisions["anchors_available"],
    }
    snapshot["active_release_pr_classification_complete"] = (
        live_prs is not None and snapshot["coverage"]["repos_complete"]
    )
    snapshot["gates"] = gate_states(config, epics, now, not hard_degraded)
    snapshot["board_freshness"] = board_freshness(snapshot)
    return hard_degraded


def recompute_snapshot_for_preview(legacy_snapshot, config, decisions_result):
    """Recompute derived signals from local data while preserving snapshot identity and citations."""
    snapshot = deepcopy(legacy_snapshot)
    hard_degraded = derive_snapshot(snapshot, config, decisions_result)
    if hard_degraded:
        for owner in snapshot["owners"]:
            owner.update(hygiene_available=False, slot_capped=None, late_prs_count=None,
                         owed_reviews_count=None, active_prs=None, slot_limit=None)
    snapshot["recommended_actions"] = recommendations(
        config, snapshot["epics"], snapshot["owners"], None, snapshot["recommended_actions"],
    )
    apply_delta(snapshot, None, "none", config)
    return snapshot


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


def valid_baseline(snapshot, current, *, day):
    stamp = snapshot_time(snapshot)
    if not stamp or stamp >= snapshot_time(current) or stamp[0].date() != day:
        return False
    if type(snapshot.get("schema_version")) is not int or any(
        snapshot.get(key) != current[key] for key in ("schema_version", "team", "project_url", "active_release")
    ):
        return False
    coverage, epics = snapshot.get("coverage"), snapshot.get("epics")
    if (not isinstance(coverage, dict) or not isinstance(epics, list)
            or any(not isinstance(epic, dict) or not isinstance(epic.get("key"), str) for epic in epics)):
        return False
    return True


def required_domains(config):
    domains = {"project", "epic_links", "repos_complete", "hygiene_display"}
    if config.decisions.get("enabled"):
        domains.update(("decisions", "decision_anchors"))
    return domains


def weakened(previous, current, config):
    return any(previous["coverage"].get(key) is True and current["coverage"].get(key) is not True
               for key in required_domains(config))


def prior_day_baseline(state, current, today, config):
    earliest = (today - timedelta(days=14)).isoformat()
    for name in reversed(state.list_dir("history")):
        if not HISTORY_FILE.fullmatch(name) or not earliest <= name[:-5] < today.isoformat():
            continue
        try:
            day = date.fromisoformat(name[:-5])
            candidate = read_saved_snapshot(state, f"history/{name}")
        except (UnsafeStatePathError, ValueError):
            continue
        if valid_baseline(candidate, current, day=day) and any(
            candidate["coverage"].get(key) is True and current["coverage"].get(key) is True
            for key in required_domains(config)
        ):
            return candidate
    return None


def apply_delta(snapshot, baseline, kind, config):
    decisions = {"decisions", "decision_anchors"}
    manual = {"project", "epic_links"}
    derived = manual | {"repos_complete", "hygiene_display"}
    if config.decisions.get("enabled"):
        derived |= decisions
    inputs = {
        "status": manual, "health": manual, "gate": manual, "derived_health": derived,
        "linked_prs": {"epic_links", "repos_complete"},
        "open_decision_ids": {"epic_links", "repos_complete"} | decisions,
        "decisions": {"epic_links"} | decisions,
    }
    compared = {field: baseline is not None and all(
        source["coverage"].get(key) is True for source in (snapshot, baseline) for key in domains
    ) for field, domains in inputs.items()}
    before = {epic["key"]: epic for epic in baseline["epics"]} if baseline is not None else {}
    changes = {}
    for epic in snapshot["epics"]:
        prior = before.get(epic["key"])
        if prior is None:
            continue
        fields = {}
        for field in inputs:
            if field == "decisions" or not compared[field] or field not in prior:
                continue
            old, new = prior[field], epic[field]
            if field == "derived_health" and (
                prior.get("hygiene_complete") is not True or epic.get("hygiene_complete") is not True
                or "Unknown" in (old, new)
            ):
                continue
            if field == "linked_prs":
                if not isinstance(old, list) or any(not isinstance(pr, dict) or not isinstance(pr.get("key"), str)
                                                    for pr in old):
                    continue
                old, new = (sorted({pr["key"] for pr in rows}) for rows in (old, new))
            if old != new:
                fields[field] = {"before": old, "after": new}
        if fields:
            changes[epic["key"]] = fields
            epic["changed_since_baseline"] = True
            epic["needs_attention"] |= status_category(config, epic) not in FINISHED

    old_ids, new_ids = set(), set()
    if compared["decisions"]:
        for ids, source in ((old_ids, baseline), (new_ids, snapshot)):
            block = source.get("decisions")
            items = block.get("items") if isinstance(block, dict) else None
            if not isinstance(items, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                                                  for item in items):
                compared["decisions"] = False
                break
            ids.update(item["id"] for item in items)
    snapshot["delta"] = {
        "baseline_kind": kind, "baseline_generated_at": baseline["generated_at"] if baseline else None,
        "compared_fields": compared, "epic_changes": changes,
        "decisions_added_to_scope": sorted(new_ids - old_ids) if compared["decisions"] else [],
        "decisions_removed_from_scope": sorted(old_ids - new_ids) if compared["decisions"] else [],
    }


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
    if graph is None or graph["error"] is not None:
        return GRAPH_COUNTS | dict.fromkeys(ACTION_COUNTS, 0)
    graph = effective(graph, now)
    totals = Counter(row.cls for row in rank(graph))
    return {**{key: totals[cls] for cls, key in enumerate(ACTION_COUNTS)},
            "register_available": graph["coverage"]["roadmap"] and graph["coverage"]["decisions"],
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


def publish_snapshot(state, snapshot, config, warnings):
    now = snapshot_time(snapshot)
    today = now[0].date()
    previous = read_saved_snapshot(state, SNAPSHOT)
    previous_time = snapshot_time(previous)
    if previous_time is not None and previous_time >= now:
        raise StaleSyncWriteError("A newer or equally recent roadmap snapshot already exists")
    archive_path = f"history/{today}.json"
    history_error = None
    baseline = archive = None
    try:
        baseline = prior_day_baseline(state, snapshot, today, config)
        archive = read_saved_snapshot(state, archive_path)
    except (OSError, UnsafeStatePathError) as exc:
        history_error = exc
    kind = "prior_day" if baseline is not None else "none"
    if not valid_baseline(archive, snapshot, day=today):
        archive = None
    if baseline is None and valid_baseline(previous, snapshot, day=today):
        baseline = archive if archive is not None and weakened(archive, previous, config) else previous
        kind = "same_day"
    apply_delta(snapshot, baseline, kind, config)
    graph = snapshot.get("graph")
    if graph is not None:
        graph, kept, read_failed = read_graph_history(state, graph, previous, now[0], warnings)
        snapshot["graph"] = graph
    state.write_json(SNAPSHOT, snapshot)
    # A transient read failure can hide healthy parts of today's archive.
    if graph is not None and not read_failed:
        write_graph_history(state, graph, kept, warnings)
    try:
        if history_error is not None:
            raise history_error
        if archive is None or not weakened(archive, snapshot, config):
            state.write_json(archive_path, {key: value for key, value in snapshot.items() if key != "graph"})
        state.prune_history(keep=30)
    except UnsafeStatePathError:
        warnings.append("history_unsafe_path")
    except OSError:
        warnings.append("history_write_failed")


def sync(config, state, client, *, sync_project=False, apply=False, hygiene_reader=read_snapshot,
         decisions_reader=None, now=None):
    state.validate()
    started_at = now or datetime.now(UTC)
    decisions_reader = decisions_reader or read_decisions
    warnings, github_errors = [], {}
    github, fields = config.github, config.project_fields
    project_id, summary_field, attachments, verified, links = None, None, {}, {}, {}
    names = {alias: fields[alias] for alias in ("status", "release_gate", "health", "pr_hygiene_summary")}
    names["gate"] = names.pop("release_gate")
    names["summary"] = names.pop("pr_hygiene_summary")

    try:
        project_id = client.project(github["org"], github["project_number"])["id"]
        project_fields = named_fields(client.fields(project_id))
        for alias, name in names.items():
            field = project_fields.get(name.casefold())
            if field is not None:
                kind, data_type = ((FIELD, "TEXT") if alias == "summary"
                                   else (SELECT, "SINGLE_SELECT"))
                check_field(field, kind, data_type, name)
        names = {alias: actual_name(project_fields, name) for alias, name in names.items()}
        summary_field = project_fields.get(fields["pr_hygiene_summary"].casefold())
        attachments = project_issue_items(client.project_items(project_id, names))
        for item in attachments.values():
            for alias in names:
                kind, attr = (("ProjectV2ItemFieldTextValue", "text") if alias == "summary"
                              else ("ProjectV2ItemFieldSingleSelectValue", "name"))
                field_value(item, alias, kind, attr)
    except IncompleteReadError as exc:
        github_errors["project"] = str(exc)
        attachments = {}
        summary_field = None

    try:
        verified, warnings = verified_epics(config, client.issues(github["primary_repo"]))
        links = issue_links(client, verified)
    except IncompleteReadError as exc:
        github_errors["epic_links"] = str(exc)

    live_prs = {}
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
    linked, unmapped, all_prs = defaultdict(list), [], []
    for identity, live in sorted(live_prs.items()):
        pr = pull_state(live, identity, hygiene)
        all_prs.append(pr)
        keys = epic_keys(config, live, identity, links)
        if keys:
            for key in keys:
                linked[key].append(pr)
        elif is_in_scope(config, identity[0], live):
            unmapped.append(pr)

    epics, summary_updates = [], []
    for key, epic in config.epics.items():
        issue = verified.get(key)
        item = attachments.get(issue["id"]) if issue else None
        epics.append(epic_state(epic, issue, item, linked[key]))

    unknown = sum(pr["hygiene_status"] == "unknown" for pr in all_prs)
    totals = {"open_prs": len(all_prs), "linked_prs": len({pr["key"] for prs in linked.values() for pr in prs}),
              "unmapped_prs": len(unmapped), "unknown_prs": unknown}
    missing = sum(pr.get("hygiene_error") == "missing_from_pr_hygiene" for pr in all_prs)
    snapshot = {
        "schema_version": 1, "team": config.team, "active_release": config.active_release,
        "active_gates": config.active_gates, "generated_at": isoformat(started_at), "project_url": config.project_url,
        "pr_hygiene": hygiene.metadata() | {"dashboard_url": config.pr_hygiene["dashboard_url"],
                                           "missing_prs_count": missing},
        "releases": list(config.releases.values()), "epics": epics, "unmapped_prs": unmapped,
        "github_read_errors": github_errors, "totals": totals,
    }
    hard_degraded = derive_snapshot(snapshot, config, decisions_reader(config.decisions), live_prs=live_prs)
    owners = owner_states(config, epics, unmapped, hygiene, all_prs, hard_degraded)
    snapshot["owners"] = owners
    snapshot["recommended_actions"] = recommendations(config, epics, owners, live_prs)

    if sync_project and summary_field is not None:
        for record in epics:
            issue = verified.get(record["key"])
            item = attachments.get(issue["id"]) if issue else None
            if (record["hygiene_complete"] and item and not item["isArchived"]
                    and field_value(item, "summary", "ProjectV2ItemFieldTextValue", "text")
                    != record["pr_hygiene_summary"]):
                summary_updates.append({"epic_key": record["key"], "item_id": item["id"],
                                        "value": record["pr_hygiene_summary"]})

    graph = graph_section(config, live_prs, hygiene, snapshot, started_at)
    if graph is not None:
        snapshot["graph"] = graph
    with state.lock("sync.lock"):
        publish_snapshot(state, snapshot, config, warnings)

        applied = []
        if apply and sync_project and summary_updates:
            live_field = named_fields(client.fields(project_id)).get(fields["pr_hygiene_summary"].casefold())
            check_field(live_field, FIELD, "TEXT", fields["pr_hygiene_summary"])
            require(live_field["id"] == summary_field["id"], "PR Hygiene Summary field changed since planning")
            for update in summary_updates:
                item = client.project_item(update["item_id"], {"summary": live_field["name"]})
                if not item or item["isArchived"] or item["project"]["id"] != project_id:
                    continue
                if field_value(item, "summary", "ProjectV2ItemFieldTextValue", "text") == update["value"]:
                    continue
                client.update_item(project_id, item["id"], live_field["id"], {"text": update["value"]})
                readback = client.project_item(item["id"], {"summary": live_field["name"]})
                require(readback and field_value(readback, "summary", "ProjectV2ItemFieldTextValue", "text")
                        == update["value"], "PR Hygiene Summary write did not persist")
                applied.append(update["epic_key"])

    if sync_project and summary_field is None:
        warnings.append("PR Hygiene Summary field is unavailable. Run bootstrap to review missing fields")
    return {
        "team": config.team, "github_read_errors": github_errors, "pr_hygiene": snapshot["pr_hygiene"],
        **totals, **graph_counts(snapshot.get("graph"), started_at), "epics": len(epics),
        "decisions": {key: snapshot["decisions"][key] for key in
                      ("available", "anchors_available", "error", "open_count", "active_blocking_count")},
        "epics_overdue": snapshot["board_freshness"]["overdue_epics_count"],
        "epics_changed": len(snapshot["delta"]["epic_changes"]),
        "summary_updates": summary_updates, "applied_summaries": applied, "warnings": warnings,
    }
