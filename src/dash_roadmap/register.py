"""Read the four independent views of the Decisions Register."""

import os
import re
from datetime import UTC, datetime
from time import monotonic

from .config import DECISIONS_ORIGIN, LOGIN, target_date
from .decisions import (
    CLOSED_STATES,
    CURSOR,
    READ_ERRORS,
    STATUSES,
    VISIBLE_ASCII,
    DecisionsHttpClient,
    InvalidResponse,
    issue_identity,
    mapping,
    optional_string,
    parse_decision,
    remaining,
    repo,
    sequence,
    trusted_origins,
)
from .pr_hygiene import isoformat, timestamp

MAX_PAGES = 20
TOTAL_TIMEOUT = 45
LISTS = {"decisions": "decision", "questions": "question", "expectations": "expectation"}
ENDPOINTS = ("roadmap", *LISTS)
RECORD_ID = re.compile(r"[RDQE]-[1-9][0-9]{0,9}", re.ASCII)
GITHUB_KINDS = {"pullRequest", "issue", "epic"}
DECISION_CLOSED = frozenset(CLOSED_STATES) | {"draft", "carriedOut", "done", "deferred", "replaced", "notADecision"}
QUESTION_OPEN = {"asked", "clarifying"}
QUESTION_CLOSED = {"answered", "withdrawn"}
EXPECTATION_OPEN = {"proposed", "asked", "countered", "agreed", "delivered"}
EXPECTATION_CLOSED = {"met", "notMet", "declined", "withdrawn"}


def string(value):
    if not isinstance(value, str):
        raise InvalidResponse
    value.encode("utf-8")
    return value


def required_text(value):
    value = optional_string(value)
    if value is None:
        raise InvalidResponse
    return value


def nullable_string(value):
    return None if value is None else string(value)


def identifier(value, prefix):
    value = string(value)
    if not value.startswith(prefix) or not RECORD_ID.fullmatch(value):
        raise InvalidResponse
    return value


def login(value):
    value = nullable_string(value)
    return value if value is not None and LOGIN.fullmatch(value) else None


def bounded_identity(value):
    name, number = issue_identity(mapping(value))
    if number >= 10**19:
        raise InvalidResponse
    return name, number


def github_key(value):
    name, number = bounded_identity(value)
    return f"{name}#{number}"


def observed_state(value, closed):
    if value == "open":
        return True, None
    if value in closed:
        return False, closed[value]
    return None, None


def observed_item(value):
    if value is None:
        return {"title": None, "open": None, "outcome": None, "closed_at": None}
    value = mapping(value)
    status = string(value["state"]) if "state" in value else None
    opened, outcome = observed_state(status, {"merged": "merged", "completed": "done", "closed": "dropped"})
    closed_at = nullable_string(value.get("closedAt"))
    if closed_at is not None:
        timestamp(closed_at)
    return {"title": nullable_string(value.get("title")), "open": opened,
            "outcome": outcome, "closed_at": closed_at}


def parse_item(row):
    item = mapping(mapping(row)["item"])
    kind = string(item["kind"])
    if kind in {"pullRequest", "issue"}:
        return {"kind": kind, "key": github_key(item), "seen": observed_item(row.get("seen"))}
    if kind in LISTS.values():
        return {"kind": kind, "key": identifier(item[kind], kind[0].upper())}
    return None


def parse_epic(view):
    epic = mapping(mapping(view)["epic"])
    anchor = epic["anchor"]
    if anchor is not None:
        name, number = bounded_identity(anchor)
        anchor = {"repo": name, "number": number}
    observed = epic["observed"]
    holds = mapping(view["inTheWay"])
    items, ignored = [], 0
    for row in sequence(epic["items"]):
        item = parse_item(row)
        if item is None:
            ignored += 1
        else:
            items.append(item)
    return {"id": identifier(epic["id"], "R"), "title": required_text(epic["title"]),
            "project": None if epic["project"] is None else repo(epic["project"]), "anchor": anchor,
            "closed": string(mapping(epic["state"])["state"]) in {"done", "dropped"},
            "milestone": None if observed is None else nullable_string(mapping(observed).get("milestone")),
            "items": items, "ignored": ignored,
            "holds": {name: sorted({identifier(value, singular[0].upper()) for value in sequence(holds[name])})
                      for name, singular in LISTS.items()}}


def parse_roadmap(payload):
    root = mapping(payload)
    views = list(sequence(root["uncategorized"]))
    for category in sequence(root["categories"]):
        views.extend(sequence(mapping(category)["epics"]))
    epics, anchors = {}, set()
    for view in views:
        epic = parse_epic(view)
        if epic["id"] in epics:
            raise InvalidResponse
        if epic["anchor"] is not None:
            key = github_key(epic["anchor"])
            if key in anchors:
                raise InvalidResponse
            anchors.add(key)
        epics[epic["id"]] = epic
    return {"epics": epics, "ignored_items": sum(epic["ignored"] for epic in epics.values())}


def decision_blocks(view, decision):
    by_target = {}
    links = view.get("links", decision.get("links", []))
    for link in sequence(links):
        if string(mapping(link)["direction"]) != "blocks":
            continue
        target = mapping(link["target"])
        kind = string(target["kind"])
        if kind not in GITHUB_KINDS:
            continue
        key = github_key(target)
        opened, outcome = None, None
        if kind == "pullRequest" and target.get("observed") is not None:
            observed = mapping(target["observed"])
            opened, outcome = observed_state(string(observed["state"]), {"merged": "merged", "closed": "closed"})
        identity = (kind, key)
        value = (opened, outcome)
        if identity in by_target and by_target[identity] != value:
            value = (None, None)
        by_target[identity] = value
    return [{"kind": kind, "key": key, "open": opened, "outcome": outcome}
            for (kind, key), (opened, outcome) in sorted(by_target.items())]


def parse_register_decision(view, origin):
    decision = mapping(view["decision"])
    status = string(mapping(decision["status"])["state"])
    if status in DECISION_CLOSED:
        return None
    visibility = string(decision["visibility"])
    if visibility in {"restricted", "local"}:
        return None
    actor = login(decision.get("decider"))
    frees = mapping(view.get("frees", decision.get("frees", {})))
    frees = {key: frees[key] for key in ("pullRequests", "issues", "epicNextSteps") if key in frees}
    # Project the view before calling the shared parser so v1-only fields cannot invalidate it.
    clean = {key: decision[key] for key in ("id", "question", "createdAt", "importance", "cannotBeUndone")
             if key in decision}
    clean.update(visibility=visibility, status={"state": status}, decider=actor)
    copy = {key: view[key] for key in ("level", "computedLevel") if key in view}
    parsed = parse_decision(copy | {"decision": clean, "frees": frees}, origin)
    if parsed is None:
        return None
    picks_agree = "picks" in view and string(view["picks"]) == "agree"
    return {key: parsed[key] for key in ("id", "question", "level", "status", "created_at", "decider")} | {
        "irreversible": parsed["cannot_be_undone"], "frees_prs": parsed["frees_prs"],
        "frees_issues": frees.get("issues", 0), "frees_next_steps": frees.get("epicNextSteps", 0),
        "picks_agree": picks_agree, "blocks": decision_blocks(view, decision),
    }


def about(values):
    targets = set()
    for value in sequence(values):
        kind = string(mapping(value)["kind"])
        if kind in GITHUB_KINDS:
            targets.add((kind, github_key(value)))
        elif kind == "decision":
            targets.add((kind, identifier(value["decision"], "D")))
    return [{"kind": kind, "key": key} for kind, key in sorted(targets)]


def visible(view, record):
    visibility = record.get("visibility", view.get("visibility", "team"))
    if string(visibility) not in {"team", "restricted", "local"}:
        raise InvalidResponse
    return visibility == "team"


def parse_question(view, origin):
    value = mapping(view["question"])
    if not visible(view, value):
        return None
    status = string(mapping(value["state"])["state"])
    if status not in QUESTION_OPEN | QUESTION_CLOSED:
        raise InvalidResponse
    created_at = string(value["createdAt"])
    timestamp(created_at)
    overdue = view.get("responseOverdue", False)
    if type(overdue) is not bool:
        raise InvalidResponse
    item = {"id": identifier(value["id"], "Q"), "question": required_text(value["question"]),
            "waits_on": login(view.get("waitsOn")), "overdue": overdue,
            "created_at": created_at, "blocks": about(value["blocks"])}
    return item if status in QUESTION_OPEN else None


def parse_expectation(view, origin):
    value = mapping(view["expectation"])
    if not visible(view, value):
        return None
    status = string(mapping(value["state"])["state"])
    if status not in EXPECTATION_OPEN | EXPECTATION_CLOSED:
        raise InvalidResponse
    expected = mapping(value["expectedOf"])
    kind = string(expected["kind"])
    if kind == "person":
        actor = login(string(expected["login"]))
    elif kind == "team":
        string(expected["team"])
        actor = login(expected["answers"])
    else:
        raise InvalidResponse
    item = {"id": identifier(value["id"], "E"), "what": required_text(value["what"]),
            "waits_on": login(view.get("waitsOn")), "expected_login": actor,
            "due": target_date(string(value["due"])), "agreed": status in {"agreed", "delivered"},
            "about": about(value["about"])}
    return item if status in EXPECTATION_OPEN else None


PARSERS = {"decisions": parse_register_decision, "questions": parse_question, "expectations": parse_expectation}
QUERIES = {"roadmap": {"show": "all"}, "decisions": {"status": STATUSES, "limit": 100},
           "questions": {"show": "open", "limit": 100}, "expectations": {"show": "open", "limit": 100}}


def read_endpoint(client, name, origin, deadline):
    path = f"/api/v1/{name}"
    query = QUERIES[name].copy()
    if name == "roadmap":
        return parse_roadmap(client.get(path, query, deadline))
    items, seen_ids, seen_cursors = {}, set(), set()
    for _ in range(MAX_PAGES):
        remaining(deadline)
        page = mapping(client.get(path, query, deadline))
        for raw in sequence(page["items"]):
            view = mapping(raw)
            item = PARSERS[name](view, origin)
            raw_id = view[LISTS[name]].get("id")
            if isinstance(raw_id, str) and RECORD_ID.fullmatch(raw_id):
                if raw_id in seen_ids:
                    raise InvalidResponse
                seen_ids.add(raw_id)
            if item is not None:
                items[item["id"]] = item
        cursor = page["nextCursor"]
        if cursor is None:
            return {"items": items}
        if not isinstance(cursor, str) or not CURSOR.fullmatch(cursor) or cursor in seen_cursors:
            raise InvalidResponse
        seen_cursors.add(cursor)
        query["cursor"] = cursor
    raise InvalidResponse


def unread_register(code):
    return {"fetched_at": None,
            "roadmap": {"ok": False, "error": code, "epics": {}, "ignored_items": 0},
            **{name: {"ok": False, "error": code, "items": {}} for name in LISTS}}


def read_register(settings, *, environ=None, now=None) -> dict:
    environ = os.environ if environ is None else environ
    origin = settings.get("base_url", DECISIONS_ORIGIN)
    if not settings.get("enabled"):
        return unread_register("register_disabled")
    if origin not in trusted_origins(environ):
        return unread_register("register_untrusted_origin")
    if settings.get("provider", "http") != "http":
        return unread_register("register_unsupported_provider")
    token = environ.get("DASH_ROADMAP_DECISIONS_TOKEN", "")
    if not isinstance(token, str) or not VISIBLE_ASCII.fullmatch(token):
        return unread_register("register_unconfigured")
    client = DecisionsHttpClient(origin, token, environ)
    deadline = monotonic() + TOTAL_TIMEOUT
    result = unread_register("register_unavailable")
    for name in ENDPOINTS:
        try:
            remaining(deadline)
            values = read_endpoint(client, name, origin, deadline)
            remaining(deadline)
        except READ_ERRORS:
            continue
        except (ValueError, KeyError):
            result[name]["error"] = "register_invalid_response"
        else:
            result[name] = values | {"ok": True, "error": None}
    if any(result[name]["ok"] for name in ENDPOINTS):
        result["fetched_at"] = isoformat(now or datetime.now(UTC))
    return result
