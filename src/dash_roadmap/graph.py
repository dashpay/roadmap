"""Join register, GitHub and hygiene facts into a release graph."""

import json
from collections import defaultdict
from copy import deepcopy
from datetime import date, timedelta

from .config import LOGIN
from .github_client import key_from_node
from .pr_hygiene import ENDPOINTS, hygiene_degradation_reasons, isoformat, timestamp
from .register import ENDPOINTS as REGISTER_ENDPOINTS
from .register import LISTS

KIND_INPUTS = {
    "decide": frozenset({"decisions"}),
    "answer": frozenset({"questions"}),
    "deliver": frozenset({"expectations"}),
    "re-date": frozenset({"roadmap"}),
    "close-out": frozenset({"roadmap", "decisions", "questions", "expectations", "github"}),
    "track": frozenset({"roadmap", "github"}),
    "unblock-review": frozenset({"decisions", "github", "hygiene"}),
    **dict.fromkeys(("review", "author-fix", "land", "stale", "hygiene"),
                    frozenset({"roadmap", "decisions", "github", "hygiene"})),
    "follow-up": frozenset(),
}
COVERAGE = (*REGISTER_ENDPOINTS, "github", "hygiene")
ITEM_MAPS = {"pullRequest": "prs", "issue": "issues", **{kind: name for name, kind in LISTS.items()}}
NODE_MAPS = ("epics", *ITEM_MAPS.values())
GATE_FIELDS = ("id", "label", "release", "target_date", "blocking", "active", "epics")
HYGIENE_FIELDS = ("stage", "engine_state", "lateness", "objectors", "since")
BASELINE_INPUTS = ("roadmap", "decisions", "github")
UNKNOWN = {"open": None, "outcome": None, "closed_at": None, "title": None}


def available(kind, coverage) -> bool:
    return kind in KIND_INPUTS and all(coverage.get(source) is True for source in KIND_INPUTS[kind])


def empty_delta():
    return {"baseline_at": None, "opened": [], "closed": [], "merged": [], "dropped": []}


def base_graph(config, now):
    generated_at = isoformat(now)
    release = config.releases[config.active_release]
    return {"schema_version": 1, "team": config.team, "generated_at": generated_at, "today": generated_at[:10],
            "error": None, "limits": {"max_age_hours": config.pr_hygiene["max_snapshot_age_hours"]},
            "coverage": dict.fromkeys(COVERAGE, False),
            "register": {"fetched_at": None, "last_ok_at": None, "ignored_items": 0,
                         "errors": dict.fromkeys(REGISTER_ENDPOINTS)},
            "hygiene": {"generated_at": None, "oldest_at": None, "code": "unavailable"},
            "release": {"id": config.active_release, "lead": config.overlay.get("lead"),
                        "milestone": release["milestone"], "branches": list(release.get("branches", []))},
            "gates": {key: {field: deepcopy(gate[field]) for field in GATE_FIELDS}
                      for key, gate in config.overlay.get("gates", {}).items()},
            **{name: {} for name in NODE_MAPS}, "action_days": {}, "delta": empty_delta()}


def unread_gate(gate):
    return {key: gate[key] for key in GATE_FIELDS} | {
        "state": "unread", "days": None, "until": None, "missing_epics": [],
    }


def unread_projection(graph, code):
    return graph | {"coverage": dict.fromkeys(COVERAGE, False),
                    "register": graph["register"] | {"fetched_at": None, "ignored_items": 0},
                    "hygiene": graph["hygiene"] | {"code": code},
                    "gates": {key: unread_gate(gate) for key, gate in graph["gates"].items()},
                    **{name: {} for name in NODE_MAPS}, "delta": empty_delta(), "action_days": {}}


def failed_graph(config, now, code) -> dict:
    return unread_projection(base_graph(config, now) | {"error": code}, "unavailable")


def valid_time(value):
    try:
        return timestamp(value)
    except ValueError:
        return None


def within_age(stamp, now, limit):
    return stamp is not None and (now - limit, "000") <= stamp <= (now, "000")


def effective(graph, now) -> dict:
    graph = deepcopy(graph)
    stamp = valid_time(graph["generated_at"])
    limit = timedelta(hours=graph["limits"]["max_age_hours"])
    if not within_age(stamp, now, limit):
        return unread_projection(graph, "snapshot_old")
    if graph["coverage"]["hygiene"]:
        oldest = valid_time(graph["hygiene"]["oldest_at"])
        if not within_age(oldest, now, limit):
            graph["coverage"]["hygiene"] = False
            graph["hygiene"]["code"] = "unavailable" if oldest is None else "expired"
    if not graph["coverage"]["hygiene"]:
        for pr in graph["prs"].values():
            pr["hygiene"] = None
    return graph


def hygiene_metadata(config, hygiene, coverage, now):
    stamps = [hygiene.endpoint_timestamps.get(name) for name in ENDPOINTS]
    stamps.extend(hygiene.repo_data.get(name, {}).get("data_as_of") for name in config.repos)
    parsed = [valid_time(value) for value in stamps]
    oldest = min(stamps, key=timestamp) if all(parsed) else None
    limit = timedelta(hours=config.pr_hygiene["max_snapshot_age_hours"])
    expired = any(stamp is not None and not within_age(stamp, now, limit) for stamp in parsed)
    if coverage:
        code = None
    elif expired or hygiene.expired_repos:
        code = "expired"
    elif hygiene.mixed_snapshots:
        code = "mixed"
    elif hygiene.stale_repos:
        code = "stale"
    else:
        code = "unavailable"
    return {"generated_at": hygiene.generated_at, "oldest_at": oldest, "code": code}


def pull_key(identity):
    return f"{identity[0]}#{identity[1]}"


def pr_stacks(live, release):
    heads, children = defaultdict(set), defaultdict(set)
    for (repo, number), pr in live.items():
        head = pr.get("headRefName")
        if head and pr.get("isCrossRepository") is not True:
            heads[repo, head].add((repo, number))
    roots = set()
    branches = release.get("branches", [])
    for identity, pr in live.items():
        milestone = (pr.get("milestone") or {}).get("title")
        if pr.get("baseRefName") in branches or milestone == release["milestone"]:
            roots.add(identity)
        for parent in heads.get((identity[0], pr.get("baseRefName")), ()):
            if parent != identity:
                children[parent].add(identity)

    def reachable(start, edges):
        seen, pending = set(start), list(start)
        while pending:
            node = pending.pop()
            for neighbor in edges.get(node, ()):
                if neighbor not in seen:
                    seen.add(neighbor)
                    pending.append(neighbor)
        return seen

    in_release = reachable(roots, children)
    counts = {identity: len(reachable({identity}, children)) - 1 for identity in children}
    return in_release, counts


def item_index(epics):
    membership = defaultdict(set)
    seen = defaultdict(list)
    anchors = {}
    for identifier, epic in epics.items():
        if epic["anchor"] is not None:
            anchor = epic["anchor"]
            anchors[pull_key((anchor["repo"], anchor["number"]))] = identifier
        for item in epic["items"]:
            identity = item["kind"], item["key"]
            membership[identity].add(identifier)
            if "seen" in item:
                seen[identity].append(item["seen"])
    return membership, seen, anchors


def observed(rows):
    known = [row for row in rows if row["open"] is not None]
    if not known:
        return min(rows, key=lambda row: row["title"] or "") if rows else UNKNOWN
    if len({(row["open"], row["outcome"]) for row in known}) != 1:
        return UNKNOWN
    return max(known, key=lambda row: (valid_time(row["closed_at"]) or (), row["title"] or ""))


def hygiene_fields(hygiene, identity):
    row = hygiene.lookup(identity)[0] if hygiene is not None else None
    if row is None:
        return None
    asks = [{"area": ask["area"], "approvers": list(ask["approvers"])} for ask in row.get("asks", [])]
    return {field: deepcopy(row.get(field)) for field in HYGIENE_FIELDS} | {"asks": asks}


def pull_nodes(config, live, release, failed, hygiene, membership, seen, anchors, decisions):
    in_release, children = pr_stacks(live, release)
    decision_links = defaultdict(list)
    for decision in decisions.values():
        for link in decision["blocks"]:
            if link["kind"] == "pullRequest":
                decision_links[link["key"]].append(link | {"title": None, "closed_at": None})

    closes = {pull_key(identity): sorted({pull_key(key_from_node(issue)) for issue in pr["closing_issues"]})
              for identity, pr in live.items()}
    for key, issues in closes.items():
        identity = ("pullRequest", key)
        if not membership.get(identity):
            linked = set().union(*(membership.get(("issue", issue), set()) for issue in issues))
            linked.update(anchors[issue] for issue in issues if issue in anchors)
            if linked:
                membership[identity] = linked

    keys = {key for kind, key in membership if kind == "pullRequest"} | decision_links.keys()
    keys |= {pull_key(identity) for identity in in_release}
    nodes = {}
    for key in sorted(keys):
        repo, number = key.rsplit("#", 1)
        identity = repo, int(number)
        pr = live.get(identity)
        seen_state = observed(seen.get(("pullRequest", key), []))
        decision_state = observed(decision_links.get(key, []))
        if pr is not None:
            truth = UNKNOWN | {"open": True, "title": pr["title"]}
        elif repo in config.repos and repo not in failed:
            evidence = next((row for row in (seen_state, decision_state) if row["open"] is False), UNKNOWN)
            truth = evidence | {"open": False}
        else:
            truth = seen_state if seen_state["open"] is not None or decision_state["open"] is None else decision_state
        author = (pr.get("author") or {}).get("login") if pr is not None else None
        nodes[key] = {field: truth[field] for field in UNKNOWN} | {
            "key": key, "repo": repo, "number": identity[1],
            "author": author if isinstance(author, str) and LOGIN.fullmatch(author) else None,
            "draft": pr.get("isDraft") if pr is not None else None,
            "base": pr.get("baseRefName") if pr is not None else None,
            "milestone": (pr.get("milestone") or {}).get("title") if pr is not None else None,
            "in_release": None if repo in failed else identity in in_release,
            "epics": sorted(membership.get(("pullRequest", key), ())),
            "closes": closes.get(key, []), "children": children.get(identity, 0), "blocked_by": [],
            "hygiene": hygiene_fields(hygiene, identity),
        }
    return nodes


def target_epics(target, membership, anchors, decisions):
    kind, key = target["kind"], target["key"]
    epics = set(membership.get((kind, key), ()))
    if kind == "decision":
        epics.update(decisions.get(key, {}).get("epics", ()))
    elif kind in {"issue", "epic"} and key in anchors:
        epics.add(anchors[key])
    return epics


def link_register_nodes(graph, epics, membership, anchors):
    for name, singular in LISTS.items():
        for key, epic in epics.items():
            for identifier in epic["holds"][name]:
                membership[singular, identifier].add(key)
        for identifier, node in graph[name].items():
            epics_for_node = set(membership.get((singular, identifier), ()))
            for target in node["about" if name == "expectations" else "blocks"]:
                epics_for_node.update(target_epics(target, membership, anchors, graph["decisions"]))
            node["epics"] = sorted(epics_for_node)


def add_open_holds(graph, epics, all_holds, epic_nodes):
    # A successful list hides holds that lack a visible record. An unread list leaves the roadmap's hold ids intact.
    for name, singular in LISTS.items():
        for key, epic in epics.items():
            if graph["coverage"][name]:
                hidden = set(epic["holds"][name]) - graph[name].keys()
                epic_nodes[key]["hidden_holds"] += len(hidden)
                if name == "expectations" and hidden:
                    epic_nodes[key]["due_uncertain"] = True
            else:
                item_holds = {item["key"] for item in epic["items"] if item["kind"] == singular}
                held = set(epic["holds"][name]) | (item_holds & all_holds[name])
                epic_nodes[key]["open"][name].update(held)
                epic_nodes[key]["unknown"] += len(item_holds - held)
        for identifier, node in graph[name].items():
            for key in node["epics"]:
                epic_nodes[key]["open"][name].add(identifier)


def make_epics(config, graph, epics):
    gates = {key: gate for gate in graph["gates"].values() for key in gate["epics"]}
    milestones = {release["milestone"]: key for key, release in config.releases.items()}
    nodes = {}
    for identifier, raw in epics.items():
        gate = gates.get(identifier)
        committed = not raw["closed"] and gate is not None and gate["active"]
        nodes[identifier] = {field: raw[field] for field in ("id", "title", "project", "anchor")} | {
            "release": gate["release"] if gate else milestones.get(raw["milestone"]),
            "gate": gate["id"] if gate else None, "committed": committed,
            "due": gate["target_date"] if gate else None,
            "due_uncertain": not raw["closed"] and not graph["coverage"]["expectations"],
            "done": 0, "dropped": 0, "closed_other": 0, "unknown": raw["ignored"], "hidden_holds": 0,
            "open": {name: set() for name in ITEM_MAPS.values()},
        }
    for name in ("prs", "issues"):
        for key, node in graph[name].items():
            if node["open"] is True:
                for identifier in node["epics"]:
                    nodes[identifier]["open"][name].add(key)
    for identifier, raw in epics.items():
        seen = set()
        for item in raw["items"]:
            name, key = ITEM_MAPS[item["kind"]], item["key"]
            if name not in {"prs", "issues"} or (name, key) in seen:
                continue
            seen.add((name, key))
            node = graph[name][key]
            if node["open"] is None:
                nodes[identifier]["unknown"] += 1
            elif node["open"] is False:
                count = {"merged": "done", "done": "done", "dropped": "dropped"}.get(node["outcome"], "closed_other")
                nodes[identifier][count] += 1
    all_holds = {name: {key for epic in epics.values() for key in epic["holds"][name]} for name in LISTS}
    add_open_holds(graph, epics, all_holds, nodes)
    for identifier, node in nodes.items():
        raw = epics[identifier]
        gate = gates.get(identifier)
        node["open"] = {name: sorted(keys) for name, keys in node["open"].items()}
        node["complete"] = (
            node["unknown"] == node["hidden_holds"] == 0
            and all(graph["coverage"][name] for name in (*REGISTER_ENDPOINTS, "github"))
        )
        if raw["closed"]:
            node["status"] = "closed"
        elif any(node["open"].values()):
            node["status"] = "open"
        elif not node["complete"]:
            node["status"] = "unverified"
        else:
            node["status"] = "ready" if raw["items"] else "empty"
        node["extended"] = (not raw["closed"] and gate is None and node["release"] in {None, config.active_release}
                            and any(graph["prs"][key]["in_release"] is True for key in node["open"]["prs"]))
        due = max((graph["expectations"][key]["due"] for key in node["open"]["expectations"]
                   if key in graph["expectations"] and graph["expectations"][key]["agreed"]), default=None)
        node["due"] = due or node["due"]
        node["overdue"] = bool(node["committed"] and gate["blocking"] and node["due"]
                               and node["due"] < graph["today"] and not node["due_uncertain"])
    return nodes


def gate_state(gate, epics, today):
    date_value = gate["target_date"]
    days = (date.fromisoformat(date_value) - date.fromisoformat(today)).days if date_value else None
    missing = sorted(set(gate["epics"]) - epics.keys())
    nodes = [epics[key] for key in gate["epics"] if key in epics]
    committed = [node for node in nodes if node["committed"]]
    past = days is not None and days < 0
    until = None
    if not gate["epics"]:
        state = "no_scope"
    elif past and any(node["overdue"] for node in committed):
        state = "overdue"
    elif past and any(node["due_uncertain"] for node in committed):
        state = "uncertain"
    elif all(node["status"] == "closed" for node in nodes):
        state = "missing" if missing else "closed"
    elif days is None:
        state = "undated"
    elif past and committed and all(node["due"] and node["due"] >= today for node in committed):
        state = "deferred"
        until = max(node["due"] for node in committed)
        days = None
    else:
        state = "due_today" if days == 0 else "upcoming"
    return gate | {"state": state, "days": days, "until": until, "missing_epics": missing}


def finish_edges(graph):
    epics, prs = graph["epics"], graph["prs"]

    def epic_priority(key):
        node = epics[key]
        return (node["status"] == "closed", not node["committed"], node["due"] or "9999-12-31",
                not node["extended"], int(key[2:]))

    def scoped_pr(key):
        pr = prs.get(key)
        return pr is not None and pr["open"] is True and pr["in_release"] is not False

    for name in ITEM_MAPS.values():
        for node in graph[name].values():
            node["epics"].sort(key=epic_priority)
    for identifier, decision in graph["decisions"].items():
        targets = sorted(block["key"] for block in decision["blocks"] if block["kind"] == "pullRequest")
        decision["blocks_prs"] = [key for key in targets if prs[key]["open"] is True]
        for key in targets:
            prs[key]["blocked_by"].append(identifier)
    for pr in prs.values():
        pr["active"] = pr["in_release"] is True or any(epics[key]["committed"] for key in pr["epics"])
    for name in LISTS:
        for node in graph[name].values():
            targets = node["about" if name == "expectations" else "blocks"]
            node["in_scope"] = (any(epics[key]["committed"] or epics[key]["extended"] for key in node["epics"])
                                or any(target["kind"] == "pullRequest" and scoped_pr(target["key"])
                                       for target in targets))


def build_graph(config, register, live_prs, hygiene, snapshot, now) -> dict:
    graph = base_graph(config, now)
    failed = set(config.repos) & snapshot.get("github_read_errors", {}).keys()
    hygiene_ok = not hygiene_degradation_reasons(snapshot, include_github=False)
    coverage = {name: register[name]["ok"] is True for name in REGISTER_ENDPOINTS}
    graph["coverage"] = coverage | {"github": not failed, "hygiene": hygiene_ok}
    graph["register"] = {"fetched_at": register["fetched_at"],
                         "last_ok_at": graph["generated_at"] if coverage["roadmap"] else None,
                         "ignored_items": register["roadmap"]["ignored_items"] if coverage["roadmap"] else 0,
                         "errors": {name: register[name]["error"] for name in REGISTER_ENDPOINTS}}
    graph["hygiene"] = hygiene_metadata(config, hygiene, hygiene_ok, now)
    for name in LISTS:
        if coverage[name]:
            graph[name] = dict(sorted(deepcopy(register[name]["items"]).items()))
    epics = register["roadmap"]["epics"] if coverage["roadmap"] else {}
    membership, seen, anchors = item_index(epics)
    live = {key: value for key, value in live_prs.items() if key[0] in config.repos and key[0] not in failed}
    graph["prs"] = pull_nodes(config, live, graph["release"], failed, hygiene if hygiene_ok else None,
                              membership, seen, anchors, graph["decisions"])
    graph["issues"] = {key: observed(seen["issue", key]) | {"key": key, "epics": sorted(membership["issue", key])}
                       for kind, key in sorted(seen) if kind == "issue"}
    link_register_nodes(graph, epics, membership, anchors)
    graph["epics"] = make_epics(config, graph, dict(sorted(epics.items())))
    finish_edges(graph)
    graph["gates"] = {key: gate_state(gate, graph["epics"], graph["today"]) if coverage["roadmap"] else unread_gate(gate)
                      for key, gate in graph["gates"].items()}
    return graph


def baseline_eligible(graph):
    return graph.get("error") is None and all(graph["coverage"].get(name) is True for name in BASELINE_INPUTS)


def valid_history_parts(entry, day, team, now):
    if (not isinstance(entry, dict) or type(entry.get("schema_version")) is not int or entry["schema_version"] != 1
            or entry.get("team") != team or entry.get("date") != day):
        return {}
    try:
        if date.fromisoformat(day).isoformat() != day:
            return {}
    except ValueError:
        return {}
    current = now, "000"
    parts = {}
    latest = valid_time(entry.get("last_ok_at"))
    if latest is not None and latest <= current:
        parts["last_ok_at"] = entry["last_ok_at"]
    for part in ("baseline", "days"):
        value = entry.get(part)
        if not isinstance(value, dict):
            continue
        generated = valid_time(value.get("generated_at"))
        if generated is None or generated >= current or generated[0].date().isoformat() != day:
            continue
        if part == "baseline" and valid_baseline(value, team):
            parts[part] = value
        if part == "days" and isinstance(value.get("release"), str) and isinstance(value.get("values"), dict):
            if all(isinstance(key, str) and key and type(count) is int and count >= 1
                   for key, count in value["values"].items()):
                parts[part] = value
    return parts


def valid_baseline(part, team):
    graph = part.get("graph")
    if (not isinstance(graph, dict) or type(graph.get("schema_version")) is not int or graph["schema_version"] != 1
            or graph.get("team") != team or graph.get("generated_at") != part["generated_at"]
            or not all(isinstance(graph.get(name), dict) for name in (*NODE_MAPS, "release", "coverage"))
            or not baseline_eligible(graph)):
        return False
    if not all(isinstance(key, str) and isinstance(row, dict) and row.get("id") == key
               and type(row.get("in_scope")) is bool for key, row in graph["decisions"].items()):
        return False
    try:
        ensure_serializable(graph)
    except (ValueError, TypeError, RecursionError):
        return False
    return True


def ensure_serializable(graph):
    json.dumps(graph, ensure_ascii=False, allow_nan=False).encode("utf-8")


def with_history(graph, history) -> dict:
    now, _ = timestamp(graph["generated_at"])
    today = now.date()
    last_ok = graph["register"]["last_ok_at"]
    baseline = None
    for day, entry in history.items():
        parts = valid_history_parts(entry, day, graph["team"], now)
        value = parts.get("last_ok_at")
        if value is not None and (last_ok is None or timestamp(value) > timestamp(last_ok)):
            last_ok = value
        candidate = parts.get("baseline")
        if (candidate is not None and timedelta(days=1) <= today - date.fromisoformat(day) <= timedelta(days=14)
                and candidate["graph"]["release"].get("id") == graph["release"]["id"]
                and (baseline is None or timestamp(candidate["generated_at"]) > timestamp(baseline["generated_at"]))):
            baseline = candidate
    delta = empty_delta()
    if baseline is not None and baseline_eligible(graph):
        at = timestamp(baseline["generated_at"])
        decisions = graph["decisions"]
        delta.update(baseline_at=baseline["generated_at"],
                     opened=sorted(key for key, row in decisions.items()
                                   if row["in_scope"] and (valid_time(row["created_at"]) or at) > at),
                     closed=sorted(key for key, row in baseline["graph"]["decisions"].items()
                                   if row["in_scope"] and key not in decisions))
        for key, pr in sorted(graph["prs"].items()):
            if pr["open"] is not False or (valid_time(pr["closed_at"]) or at) <= at:
                continue
            if any(graph["epics"][epic]["committed"] or graph["epics"][epic]["extended"] for epic in pr["epics"]):
                if pr["outcome"] in ("merged", "dropped"):
                    delta[pr["outcome"]].append(key)
    return graph | {"register": graph["register"] | {"last_ok_at": last_ok}, "delta": delta}
