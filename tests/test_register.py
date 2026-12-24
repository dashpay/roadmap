import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from graph_fixture import (
    NOW,
    STAMP,
    decision,
    epic,
    expectation,
    item,
    link,
    payloads,
    question,
    target,
    world,
)

from dash_roadmap import decisions, graph, register
from dash_roadmap.config import DECISIONS_ORIGIN

SETTINGS = {"enabled": True}
ENV = {"DASH_ROADMAP_DECISIONS_TOKEN": "synthetic-credential"}
ENDPOINTS = ("roadmap", "decisions", "questions", "expectations")


class MockResponse:
    status = 200
    headers = {}

    def __init__(self, data):
        self.data = json.dumps(data).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, limit):
        return self.data[:limit]


def read(monkeypatch, data, *, settings=SETTINGS, environ=ENV, pages=None):
    requests = []

    def open_request(request, timeout):
        parsed = urlsplit(request.full_url)
        endpoint = parsed.path.rsplit("/", 1)[-1]
        query = parse_qs(parsed.query)
        requests.append((request, parsed, query, timeout))
        value = pages(endpoint, query) if pages and endpoint == "decisions" else data[endpoint]
        return MockResponse(value)

    monkeypatch.setattr(decisions, "build_opener", lambda *args: SimpleNamespace(open=open_request))
    return register.read_register(settings, environ=environ, now=NOW), requests


def assert_local_failure(result, endpoint):
    assert {name for name in ENDPOINTS if not result[name]["ok"]} == {endpoint}
    assert result[endpoint]["error"] == "register_invalid_response"
    assert not result[endpoint]["epics" if endpoint == "roadmap" else "items"]


def test_register_uses_pinned_read_only_endpoints(monkeypatch):
    result, requests = read(monkeypatch, payloads())
    assert result["fetched_at"] == STAMP
    assert all(result[name]["ok"] for name in ENDPOINTS)
    assert [parsed.path for _, parsed, _, _ in requests] == [f"/api/v1/{name}" for name in ENDPOINTS]
    assert [query for _, _, query, _ in requests] == [
        {"show": ["all"]}, {"status": ["needsYou,grading"], "limit": ["100"]},
        {"show": ["open"], "limit": ["100"]}, {"show": ["open"], "limit": ["100"]},
    ]
    for request, parsed, _, timeout in requests:
        assert f"{parsed.scheme}://{parsed.netloc}" == DECISIONS_ORIGIN
        assert request.get_method() == "GET" and request.get_header("Accept") == "application/json"
        assert request.get_header("Authorization") == "Bearer " + ENV["DASH_ROADMAP_DECISIONS_TOKEN"]
        assert 0 < timeout <= 15


@pytest.mark.parametrize(("settings", "env", "error"), [
    ({}, ENV, "disabled"),
    (SETTINGS, {}, "unconfigured"),
    (SETTINGS, {"DASH_ROADMAP_DECISIONS_TOKEN": "invalid\nvalue"}, "unconfigured"),
    (SETTINGS | {"base_url": "https://example.invalid"}, ENV, "untrusted_origin"),
    (SETTINGS | {"provider": "isolated_cli"}, ENV, "unsupported_provider"),
])
def test_preconditions(monkeypatch, settings, env, error):
    result, requests = read(monkeypatch, payloads(), settings=settings, environ=env)
    assert not requests
    assert {result[name]["error"] for name in ENDPOINTS} == {f"register_{error}"}


@pytest.mark.parametrize("case", ["good", "ignored", "cursor", "identifier", "limit"])
def test_pagination(monkeypatch, case):
    seen = []

    def page(_, query):
        seen.append(query)
        if len(seen) == 1 or case == "ignored":
            return {"items": [decision(1)], "nextCursor": "second + page", "extra": {}}
        cursor = {"good": None, "cursor": "second + page", "identifier": None}.get(case, str(len(seen)))
        return {"items": [decision(1 if case == "identifier" else len(seen))], "nextCursor": cursor}

    result, _ = read(monkeypatch, payloads(), pages=page)
    assert seen[1] == {"status": ["needsYou,grading"], "limit": ["100"], "cursor": ["second + page"]}
    if case == "good":
        assert set(result["decisions"]["items"]) == {"D-1", "D-2"}
    else:
        assert_local_failure(result, "decisions")
    assert len(seen) == (20 if case == "limit" else 2)


def test_all_endpoints_share_total_deadline(monkeypatch):
    calls = []
    times = [10]

    def get(_, path, query, deadline):
        assert deadline == 55
        decisions.remaining(deadline)
        calls.append(path)
        times[0] += 15
        return payloads()[path.rsplit("/", 1)[-1]]

    monkeypatch.setattr(decisions, "monotonic", lambda: times[0])
    monkeypatch.setattr(register, "monotonic", lambda: times[0])
    monkeypatch.setattr(decisions.DecisionsHttpClient, "get", get)
    result = register.read_register(SETTINGS, environ=ENV, now=NOW)
    assert len(calls) == 3
    assert [result[name]["error"] for name in ENDPOINTS] == [
        None, None, "register_unavailable", "register_unavailable",
    ]


def test_unconsumed_keys_are_ignored(monkeypatch):
    contents = payloads(epics=[epic(101, items=[item(901)])],
                        decisions=[decision(1, links=[link(801)])],
                        questions=[question(target(901))],
                        expectations=[expectation(target(901))])

    def decorate(value):
        if isinstance(value, dict):
            for child in value.values():
                decorate(child)
            value["extra"] = "\ud800"
        elif isinstance(value, list):
            for child in value:
                decorate(child)

    decorate(contents)
    d = contents["decisions"]["items"][0]
    d["decision"].update(project={}, updatedAt=[], dueAt=7, whyItMatters="\ud800")
    d["decision"]["links"][0]["target"]["release"] = "irrelevant"
    contents["roadmap"]["categories"][0]["epics"][0]["epic"]["observed"]["open"] = {}
    result, _ = read(monkeypatch, contents)
    assert all(result[name]["ok"] for name in ENDPOINTS)
    assert "extra" not in str(result)


@pytest.mark.parametrize(("endpoint", "bad"), [
    ("roadmap", lambda data: data["roadmap"].pop("uncategorized")),
    ("roadmap", lambda data: data["roadmap"]["categories"][0]["epics"][0]["epic"].update(title="\ud800")),
    ("decisions", lambda data: data["decisions"].pop("nextCursor")),
    ("decisions", lambda data: data["decisions"]["items"][0].update(picks=None)),
    ("decisions", lambda data: data["decisions"]["items"][0]["decision"].pop("visibility")),
    ("questions", lambda data: data["questions"]["items"][0].update(responseOverdue=1)),
    ("questions", lambda data: data["questions"]["items"][0]["question"].update(state={"state": "other"})),
    ("expectations", lambda data: data["expectations"]["items"][0]["expectation"].update(due="2027-02-30")),
])
def test_bad_consumed_fields_fail_independently(monkeypatch, endpoint, bad):
    data = payloads(epics=[epic(101)], decisions=[decision(1)], questions=[question()], expectations=[expectation()])
    bad(data)
    result, _ = read(monkeypatch, data)
    assert_local_failure(result, endpoint)


@pytest.mark.parametrize("number", [10**18, 10**19, 10**599], ids=["19", "20", "600 digits"])
@pytest.mark.parametrize("position", ["item", "anchor", "link", "question", "expectation"])
def test_number_limit(monkeypatch, number, position):
    one_epic = epic(101, items=[item(number if position == "item" else 901)])
    if position == "anchor":
        one_epic["epic"]["anchor"]["number"] = number
    data = payloads(epics=[one_epic], decisions=[decision(1, links=[link(number if position == "link" else 801)])],
                    questions=[question(target(number if position == "question" else 901))],
                    expectations=[expectation(target(number if position == "expectation" else 901))])
    result, _ = read(monkeypatch, data)
    if number == 10**18:
        assert all(result[name]["ok"] for name in ENDPOINTS)
    else:
        assert_local_failure(result, {"item": "roadmap", "anchor": "roadmap", "link": "decisions",
                                      "question": "questions", "expectation": "expectations"}[position])


def test_link_state_follows_target_and_conflicts_are_unknown(monkeypatch):
    links = [link(801), link(810, "thread"), link(811, "work"), link(802, state="merged"),
             link(803, state="future"), link(804), link(804, state="closed")]
    result, _ = read(monkeypatch, payloads(decisions=[decision(1, links=links)]))
    assert [(row["key"].split("#")[1], row["open"], row["outcome"])
            for row in result["decisions"]["items"]["D-1"]["blocks"]] == [
        ("801", True, None), ("802", False, "merged"), ("803", None, None), ("804", None, None),
    ]


def test_redacted_and_inactive_records_are_dropped(monkeypatch):
    hidden = decision(1)
    hidden["decision"]["visibility"] = "restricted"
    hidden["decision"]["question"] = "\ud800"
    draft = decision(2)
    draft["decision"]["status"]["state"] = "draft"
    q = question()
    q["question"]["visibility"] = "local"
    result, _ = read(monkeypatch, payloads(decisions=[hidden, draft, decision(3)], questions=[q]))
    assert result["decisions"]["ok"] and set(result["decisions"]["items"]) == {"D-3"}
    assert result["questions"]["ok"] and not result["questions"]["items"]


@pytest.mark.parametrize("state", ["closed", "resolved", "archived", "superseded", "cancelled"])
def test_closed_decision_preserves_endpoint_coverage(monkeypatch, state):
    closed = decision(1)
    closed["decision"]["status"]["state"] = state
    data = payloads(epics=[epic(101)], decisions=[closed], questions=[question()], expectations=[expectation()])
    result, _ = read(monkeypatch, data)
    cfg, _, _, hygiene = world()
    built = graph.build_graph(cfg, result, {}, hygiene, {"pr_hygiene": hygiene.metadata()}, NOW)
    assert all(built["coverage"][name] for name in ENDPOINTS)
    assert built["decisions"] == {}
    assert set(built["epics"]) == {"R-101"}
    assert set(built["questions"]) == {"Q-21"}
    assert set(built["expectations"]) == {"E-31"}


def test_missing_seen_state_remains_unknown_and_repositories_are_normalized(monkeypatch):
    work = item(901)
    work["item"]["repo"] = "Example-Org/App"
    work["seen"].pop("state")
    result, _ = read(monkeypatch, payloads(epics=[epic(101, items=[work])]))
    entry = result["roadmap"]["epics"]["R-101"]["items"][0]
    assert entry["key"] == "example-org/app#901"
    assert entry["seen"]["open"] is None and entry["seen"]["outcome"] is None
