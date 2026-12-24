"""Rank the actions supported by an effective roadmap graph."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from typing import NamedTuple

from .config import LOGIN
from .graph import ITEM_MAPS, available
from .pr_hygiene import age_hours, nanoseconds

LATE = {"late", "very-late"}
IDLE_LIMIT = timedelta(days=14)
WAITING_ON_AUTHOR = {"waiting-author", "waiting-self-review"}
BATCH_MIN = TRACK_MIN = SOLE_MIN = 3
DUE_SOON_DAYS = 3

PR_ACTIONS = {"review", "author-fix", "land"}
BATCHABLE = PR_ACTIONS | {"decide", "answer", "deliver", "track", "close-out"}
DECISION_SEVERITY = {"critical": 3, "high": 2, "medium": 1, "low": 0}
PR_STAGE_ACTION = {"ready-for-human": "review", "ready-to-merge": "land",
                   **dict.fromkeys(WAITING_ON_AUTHOR, "author-fix")}
NANOSECONDS_PER_HOUR = 3_600 * 10**9


@dataclass(frozen=True)
class Action:
    kind: str
    target: str
    actors: tuple[str, ...]
    cls: int
    severity: int
    leverage: int
    age_hours: int | None = None
    epic: str | None = None
    refs: tuple[str, ...] = ()
    facts: tuple[tuple[str, object], ...] = ()
    members: tuple["Action", ...] = ()
    signals: tuple[str, ...] = ()
    reason: str | None = None
    inferred: bool = False
    trailing: bool = False

    @property
    def action_id(self):
        return f"{self.kind}:{self.target}"


class Verdict(NamedTuple):
    code: str
    reasons: tuple[tuple[str, str], ...] = ()


def _stage_elapsed(generated_at, since):
    if since is None:
        return None
    try:
        elapsed = nanoseconds(generated_at) - nanoseconds(since)
    except ValueError:
        return None
    return elapsed if elapsed >= 0 else None


def stage_age(generated_at, since):
    """Return whole hours in a stage, when its start time is known."""
    elapsed = _stage_elapsed(generated_at, since)
    return None if elapsed is None else elapsed // NANOSECONDS_PER_HOUR


def _valid_login(login):
    return isinstance(login, str) and LOGIN.fullmatch(login) is not None


def _canonical_logins(graph):
    logins = {graph["release"]["lead"]}
    logins.update(node["decider"] for node in graph["decisions"].values())
    logins.update(node["waits_on"] for name in ("questions", "expectations") for node in graph[name].values())
    logins.update(node["expected_login"] for node in graph["expectations"].values())
    for pr in graph["prs"].values():
        logins.add(pr["author"])
        if pr["hygiene"] is not None:
            logins.update(pr["hygiene"]["objectors"] or ())
            for ask in pr["hygiene"]["asks"]:
                logins.update(ask["approvers"])
    canonical = {}
    for login in sorted(filter(_valid_login, logins)):
        canonical.setdefault(login.casefold(), login)
    return canonical


def _actors(values, canonical):
    return tuple(canonical[key] for key in sorted({value.casefold() for value in values if _valid_login(value)}))


def _actor(canonical, *choices):
    return next((canonical[value.casefold()] for value in choices if _valid_login(value)), None)


def _last_item(target, epics):
    return int(any(epic["committed"] and epic["complete"]
                   and [key for items in epic["open"].values() for key in items] == [target] for epic in epics))


def _class(graph, kind, node, severity, epics, *, last_item=0, late=False):
    if kind == "decide":
        blocked = [graph["prs"][key] for key in node["blocks_prs"] if graph["prs"][key]["open"] is True]
        if (severity >= 2 or node["irreversible"]) and any(pr["active"] for pr in blocked):
            return 0
        medium_blocker = node["level"] == "medium" and (blocked or last_item)
    else:
        medium_blocker = False
    if severity >= 2 and any(epic["overdue"] for epic in epics):
        return 0
    in_scope = kind in PR_ACTIONS or node["in_scope"]
    if kind == "deliver" and late and in_scope:
        return 0
    if in_scope:
        return 1 if severity >= 2 or medium_blocker else 2
    return 3 if severity >= 2 else None


def _open_targets(graph, targets, open_anchors):
    open_keys = set()
    for target in targets:
        kind, key = target["kind"], target["key"]
        if kind == "epic" or (kind == "issue" and key not in graph["issues"]):
            opened = key in open_anchors
        else:
            node = graph[ITEM_MAPS[kind]].get(key)
            opened = node is not None and node.get("open", True) is True
        if opened:
            open_keys.add(key)
    return tuple(sorted(open_keys))


def _register_actions(graph, canonical, lead):
    today = date.fromisoformat(graph["today"])
    open_anchors = {f"{anchor['repo']}#{anchor['number']}" for epic in graph["epics"].values()
                    if epic["status"] != "closed" and (anchor := epic["anchor"]) is not None}
    for kind, name in (("decide", "decisions"), ("answer", "questions"), ("deliver", "expectations")):
        if not available(kind, graph["coverage"]):
            continue
        for target, node in graph[name].items():
            epics = [graph["epics"][key] for key in node["epics"]]
            last_item = days_late = 0
            if kind == "decide":
                if node["status"] not in {"needsYou", "grading"}:
                    continue
                actors = (_actor(canonical, node["decider"], lead),)
                last_item = _last_item(target, epics)
                severity = DECISION_SEVERITY[node["level"]]
                refs = tuple(node["blocks_prs"])
                facts = tuple((key, node[key]) for key in
                              ("level", "irreversible", "picks_agree", "frees_prs", "frees_issues", "frees_next_steps"))
                facts += (("last_item", bool(last_item)),)
                leverage = node["frees_prs"] + node["frees_issues"] + node["frees_next_steps"] + last_item
                age = age_hours(graph["generated_at"], node["created_at"])
            elif kind == "answer":
                actors = (_actor(canonical, node["waits_on"], lead),)
                severity = 2 if node["overdue"] else 1
                refs = _open_targets(graph, node["blocks"], open_anchors)
                facts = (("overdue", node["overdue"]),)
                leverage = max(1, len(refs))
                age = age_hours(graph["generated_at"], node["created_at"])
            else:
                if node["due"] is None:
                    continue
                days = (date.fromisoformat(node["due"]) - today).days
                if days > DUE_SOON_DAYS:
                    continue
                days_late = max(0, -days)
                actors = (_actor(canonical, node["waits_on"], node["expected_login"], lead),)
                severity = 3 if days_late else 2
                refs = _open_targets(graph, node["about"], open_anchors)
                facts = (("days_late", days_late),)
                leverage = max(1, len(refs))
                age = days_late * 24
            cls = _class(graph, kind, node, severity, epics, last_item=last_item, late=bool(days_late))
            if cls is not None:
                yield Action(kind, target, actors, cls, severity, leverage, age,
                             node["epics"][0] if epics else None, refs, facts)


def _eligible(pr, graph):
    return (pr["open"] is True and not pr["draft"] and pr["hygiene"] is not None
            and not any(key in graph["decisions"] for key in pr["blocked_by"]))


def _pr_severity(hygiene):
    if hygiene["lateness"] == "very-late":
        return 3
    return 2 if hygiene["lateness"] == "late" or hygiene["objectors"] else 1


def _sole_asks(pr, canonical):
    for ask in pr["hygiene"]["asks"]:
        actors = _actors(ask["approvers"], canonical)
        yield (pr["repo"], ask["area"], actors[0]) if len(actors) == 1 else None


def _unblock_actions(remaining, canonical, lead):
    groups = defaultdict(dict)
    for key, (pr, age) in remaining.items():
        if pr["active"] and pr["hygiene"]["engine_state"] == "ready-for-human":
            for group in _sole_asks(pr, canonical):
                if group is not None:
                    groups[group][key] = (_pr_severity(pr["hygiene"]), age)
    for (repo, area, login), members in groups.items():
        if len(members) >= SOLE_MIN:
            target = "area:" + sha256("\0".join((repo, area, login.casefold())).encode()).hexdigest()[:12]
            severity = max(score for score, _ in members.values())
            age = max((age for _, age in members.values() if age is not None), default=None)
            yield Action("unblock-review", target, (lead,), 1, severity, len(members), age,
                         refs=tuple(sorted(members)), facts=(("repo", repo), ("area", area), ("approver", login)))


def _pr_action(graph, pr, age, canonical, lead):
    hygiene = pr["hygiene"]
    stage = hygiene["engine_state"]
    kind = PR_STAGE_ACTION.get(stage)
    if kind is None or (kind == "author-fix" and hygiene["lateness"] not in LATE):
        return None
    epics = [graph["epics"][key] for key in pr["epics"]]
    if not any(epic["committed"] for epic in epics) or not available(kind, graph["coverage"]):
        return None
    if kind == "review":
        actors = _actors(hygiene["objectors"] or (), canonical)
        actors = actors or _actors((login for ask in hygiene["asks"] for login in ask["approvers"]), canonical)
        actors = actors or (lead,)
    else:
        actors = (_actor(canonical, pr["author"], lead),)
    severity = _pr_severity(hygiene)
    cls = _class(graph, kind, pr, severity, epics)
    leverage = 1 + len(pr["closes"]) + pr["children"] + _last_item(pr["key"], epics)
    facts = (("engine_state", stage),)
    if hygiene["lateness"] is not None:
        facts += (("lateness", hygiene["lateness"]),)
    return Action(kind, pr["key"], actors, cls, severity, leverage, age, pr["epics"][0], facts=facts)


def _hygiene_action(graph, eligible, grouped_keys, canonical):
    prs = {key: pr for key, pr in eligible.items()
           if pr["in_release"] is True and key not in grouped_keys and pr["hygiene"]["lateness"] in LATE
           and not any(graph["epics"][epic]["committed"] for epic in pr["epics"])}
    if not prs:
        return None
    counts = Counter(_actor(canonical, pr["author"]) for pr in prs.values())
    counts.pop(None, None)
    facts = (("count", len(prs)),)
    if counts:
        busiest = min(counts, key=lambda author: (-counts[author], author.casefold()))
        facts += (("busiest_author", busiest), ("busiest_count", counts[busiest]))
    return Action("hygiene", f"release:{graph['release']['id']}", (), 2, 0, 0,
                  refs=tuple(sorted(prs)), facts=facts)


def _pr_actions(graph, canonical, lead):
    coverage = graph["coverage"]
    if not any(available(kind, coverage) for kind in ("unblock-review", "review")):
        return
    eligible = {key: pr for key, pr in graph["prs"].items() if _eligible(pr, graph)}
    # Remove idle PRs before grouping review requests. Cleanup still sees all eligible PRs.
    idle = defaultdict(list)
    remaining = {}
    for key, pr in eligible.items():
        elapsed = _stage_elapsed(graph["generated_at"], pr["hygiene"]["since"])
        if (pr["hygiene"]["engine_state"] in PR_STAGE_ACTION and elapsed is not None
                and elapsed > IDLE_LIMIT.days * 24 * NANOSECONDS_PER_HOUR):
            if any(graph["epics"][epic]["committed"] for epic in pr["epics"]):
                idle[_actor(canonical, pr["author"])].append(key)
        else:
            remaining[key] = (pr, None if elapsed is None else elapsed // NANOSECONDS_PER_HOUR)
    if available("stale", coverage):
        for author, keys in idle.items():
            target = author.casefold() if author else "?"
            yield Action("stale", f"author:{target}", (author or lead,), 2, 0, 0, refs=tuple(sorted(keys)))

    grouped_keys = set()
    if available("unblock-review", coverage):
        for row in _unblock_actions(remaining, canonical, lead):
            grouped_keys.update(row.refs)
            yield row
    for pr, age in remaining.values():
        row = _pr_action(graph, pr, age, canonical, lead)
        if row is not None:
            yield row
    if available("hygiene", coverage):
        row = _hygiene_action(graph, eligible, grouped_keys, canonical)
        if row is not None:
            yield row


def _gate_actions(graph, lead):
    for key, gate in graph["gates"].items():
        if not (gate["active"] and gate["blocking"] and gate["state"] in {"overdue", "undated"}):
            continue
        committed = [epic for epic in gate["epics"] if graph["epics"].get(epic, {}).get("committed")]
        overdue = gate["state"] == "overdue"
        if overdue or committed:
            refs = tuple(epic for epic in committed if graph["epics"][epic]["status"] == "open")
            yield Action("re-date", f"gate:{key}", (lead,), 0 if overdue else 1, 3 if overdue else 1,
                         len(refs), -gate["days"] * 24 if overdue else None, refs=refs)


def _track_actions(graph, canonical, lead):
    untracked = defaultdict(list)
    for key, pr in graph["prs"].items():
        if pr["open"] is True and not pr["draft"] and pr["in_release"] is True and not pr["epics"]:
            author = _actor(canonical, pr["author"])
            if author is not None:
                untracked[author].append(key)
    for author, keys in untracked.items():
        if len(keys) >= TRACK_MIN:
            yield Action("track", f"author:{author.casefold()}", (lead,), 1, 1, len(keys),
                         refs=tuple(sorted(keys)), facts=(("author", author),))


def candidates(graph) -> list[Action]:
    canonical = _canonical_logins(graph)
    lead = _actor(canonical, graph["release"]["lead"])
    coverage = graph["coverage"]
    rows = list(_register_actions(graph, canonical, lead))
    rows.extend(_pr_actions(graph, canonical, lead))
    if available("re-date", coverage):
        rows.extend(_gate_actions(graph, lead))
    if available("close-out", coverage):
        rows.extend(Action("close-out", key, (lead,), 2, 0, 0, epic=key,
                           facts=(("status", node["status"]),))
                    for key, node in graph["epics"].items()
                    if node["committed"] and node["status"] in {"ready", "empty"})
    if available("track", coverage):
        rows.extend(_track_actions(graph, canonical, lead))
    return rows


def suppress(actions, graph) -> list[Action]:
    replacements = set()
    for row in actions:
        if row.kind == "unblock-review":
            facts = dict(row.facts)
            replacements.add((facts["repo"], facts["area"], facts["approver"].casefold()))
    if not replacements:
        return list(actions)
    canonical = _canonical_logins(graph)
    kept = []
    for row in actions:
        if row.kind == "review" and row.cls != 0:
            pr = graph["prs"][row.target]
            asks = [None if group is None else (group[0], group[1], group[2].casefold())
                    for group in _sole_asks(pr, canonical)]
            if asks and all(ask in replacements for ask in asks):
                covered = {ask[2] for ask in asks}
                if all(_valid_login(login) and login.casefold() in covered
                       for login in pr["hygiene"]["objectors"] or ()):
                    continue
        kept.append(row)
    return kept


def prebatch(graph) -> list[Action]:
    return suppress(candidates(graph), graph)


def _order_key(row):
    return row.cls, row.trailing, -row.leverage, -row.severity, -(row.age_hours or 0), row.action_id


def order(actions) -> list[Action]:
    return sorted(actions, key=_order_key)


def _batch_row(rows, epic):
    kind, actors, cls = rows[0].kind, rows[0].actors, rows[0].cls
    members = tuple(sorted(rows, key=lambda row: (
        not (kind == "decide" and dict(row.facts).get("picks_agree")), _order_key(row),
    )))
    names = "+".join(actor.casefold() for actor in actors)
    return Action(kind, f"batch:{names}:P{cls}:{epic or 'other'}", actors, cls,
                  max(row.severity for row in rows), max(row.leverage for row in rows),
                  max((row.age_hours for row in rows if row.age_hours is not None), default=None),
                  epic, members=members)


def batch(actions) -> list[Action]:
    groups = defaultdict(list)
    result = []
    for row in actions:
        if row.kind in BATCHABLE and 1 <= row.cls <= 3 and not row.inferred and not row.members:
            groups[row.actors, row.kind, row.cls].append(row)
        else:
            result.append(row)
    for group in groups.values():
        epics = defaultdict(list)
        for row in group:
            epics[row.epic].append(row)
        remaining = []
        for epic, rows in epics.items():
            if epic is not None and len(rows) >= BATCH_MIN:
                result.append(_batch_row(rows, epic))
            else:
                remaining.extend(rows)
        if len(remaining) >= BATCH_MIN:
            result.append(_batch_row(remaining, None))
        else:
            result.extend(remaining)
    return result


def rank(graph, attach=None) -> list[Action]:
    rows = batch(prebatch(graph))
    if attach is not None:
        rows = attach(rows)
    if len({row.action_id for row in rows}) != len(rows):
        raise ValueError("Duplicate action_id")
    return order(row for row in rows if row.cls < 3)


def action_day(action, days):
    """Return the displayable day count shared by every member of a row."""
    if action.cls >= 2 or action.inferred or action.kind == "follow-up":
        return None
    count = min(days.get(row.action_id, 0) for row in action.members or (action,))
    return count if count >= 2 else None


def verdict(graph, ranked) -> Verdict:
    if graph["error"] is not None:
        return Verdict("unknown", (("graph", graph["error"]),))
    if graph["hygiene"]["code"] == "snapshot_old":
        return Verdict("unknown", (("snapshot", "snapshot_old"),))
    coverage = graph["coverage"]
    gates = [gate for gate in graph["gates"].values() if gate["active"] and gate["blocking"]]
    codes = graph["register"]["errors"] | {"hygiene": graph["hygiene"]["code"]}
    reasons = tuple((source, codes.get(source) or "unavailable")
                    for source in ("roadmap", "decisions", "hygiene", "github") if not coverage[source])
    if reasons or any(gate["state"] == "uncertain" for gate in gates):
        return Verdict("unknown", reasons)
    if any(gate["state"] == "overdue" for gate in gates):
        return Verdict("off_track")
    if (any(gate["missing_epics"] or (gate["state"] == "undated"
            and any(graph["epics"].get(key, {}).get("committed") for key in gate["epics"])) for gate in gates)
            or any(row.cls == 0 for row in ranked)):
        return Verdict("at_risk")
    return Verdict("on_track")
