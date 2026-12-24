from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from random import Random

import pytest
from graph_fixture import (
    NOW,
    REPO,
    STAMP,
    config,
    decision,
    epic,
    expectation,
    gh_identity,
    item,
    key,
    link,
    live,
    payloads,
    question,
    target,
    world,
)
from test_register import read

from dash_roadmap import actions, graph, sync
from dash_roadmap.bootstrap import milestone_actions
from dash_roadmap.cli import sync_summary
from dash_roadmap.config import ConfigError, validate_releases
from dash_roadmap.dev_workflow import load_snapshot
from dash_roadmap.digest import render
from dash_roadmap.drift import load_verified_drift, run_drift
from dash_roadmap.pr_hygiene import isoformat
from dash_roadmap.state_guard import StateGuard, UnsafeStatePathError


def build(monkeypatch, data=None, *, prs=None, feed=None, errors=None, cfg=None, now=NOW):
    default_config, default_data, default_prs, default_feed = world()
    register, _ = read(monkeypatch, default_data if data is None else data)
    hygiene = default_feed if feed is None else feed
    state = {"pr_hygiene": hygiene.metadata(), "github_read_errors": errors or {}}
    return graph.build_graph(cfg or default_config, register, default_prs if prs is None else prs, hygiene, state, now)


def test_world_sorts_links_and_is_independent_of_input_order(monkeypatch):
    cfg, data, prs, _ = world()
    result = build(monkeypatch, data)
    assert result["decisions"]["D-3"]["epics"] == ["R-101", "R-102"]
    assert result["epics"]["R-120"]["extended"] is True
    assert not result["epics"]["R-130"]["extended"]
    assert result["prs"][key(805)]["blocked_by"] == ["D-12"]
    rng = Random(83)
    for _ in range(12):
        shuffled = deepcopy(data)
        rng.shuffle(shuffled["roadmap"]["categories"][0]["epics"])
        rng.shuffle(shuffled["decisions"]["items"])
        pairs = list(prs.items())
        rng.shuffle(pairs)
        assert build(monkeypatch, shuffled, prs=dict(pairs), cfg=cfg) == result
    data["roadmap"]["categories"][0]["epics"][0]["epic"]["state"]["state"] = "done"
    assert build(monkeypatch, data)["decisions"]["D-3"]["epics"] == ["R-102", "R-101"]


def test_item_truth_and_unknown_counts(monkeypatch):
    future = item(1, "futureKind")
    absent = item(1, "pullRequest", None)
    absent["item"]["repo"] = "example-org/other"
    result = build(monkeypatch, payloads(epics=[
        epic(101, items=[future]), epic(102, items=[future, item(909, state="completed")]),
        epic(103, items=[absent, item(2, state="new")]),
        epic(104, items=[item("D-1", "decision"), item("Q-21", "question"), item("E-31", "expectation"),
                         item(801, "pullRequest"), item(901)]),
        epic(105, items=[item(910, state="closed")]), epic(106),
    ], decisions=[decision(1)], questions=[question()], expectations=[expectation()]))
    epics = result["epics"]
    assert [epics[f"R-{i}"]["status"] for i in range(101, 107)] == [
        "unverified", "unverified", "unverified", "open", "ready", "empty",
    ]
    assert epics["R-102"]["done"] == epics["R-102"]["unknown"] == epics["R-105"]["dropped"] == 1
    assert epics["R-103"]["unknown"] == result["register"]["ignored_items"] == 2
    assert epics["R-104"]["open"] == {"prs": [key(801)], "issues": [key(901)], "decisions": ["D-1"],
                                       "questions": ["Q-21"], "expectations": ["E-31"]}


def test_unread_decisions_preserve_holds_but_never_assume_completion(monkeypatch):
    data = payloads(epics=[
        epic(101, items=[item("D-90", "decision")]),
        epic(102, holds=["D-91"]),
        epic(103, items=[item("D-91", "decision")]),
        epic(104),
    ])
    healthy = build(monkeypatch, data)
    assert healthy["epics"]["R-102"]["hidden_holds"] == 1
    assert healthy["epics"]["R-102"]["open"]["decisions"] == []
    data["decisions"]["items"] = {}
    result = build(monkeypatch, data)
    assert not result["decisions"]
    assert [row["status"] for row in result["epics"].values()] == ["unverified", "open", "open", "unverified"]
    assert result["epics"]["R-101"]["unknown"] == 1
    assert result["epics"]["R-102"]["open"]["decisions"] == result["epics"]["R-103"]["open"]["decisions"] == ["D-91"]


@pytest.mark.parametrize("membership", ["item", "hold"])
def test_unread_decision_retains_roadmap_membership_for_targets(monkeypatch, membership):
    epic_data = (epic(101, items=[item("D-1", "decision")]) if membership == "item"
                 else epic(101, holds=["D-1"]))
    about = {"kind": "decision", "decision": "D-1"}
    due = "2027-02-01"
    data = payloads(epics=[epic_data], questions=[question(about)], expectations=[expectation(about, due=due)])
    data["decisions"] = {}

    result = build(monkeypatch, data)
    assert result["coverage"]["decisions"] is False
    assert result["expectations"]["E-31"]["epics"] == ["R-101"]
    assert result["expectations"]["E-31"]["in_scope"] is True
    assert result["epics"]["R-101"]["due"] == due
    assert result["questions"]["Q-21"]["epics"] == ["R-101"]
    assert result["questions"]["Q-21"]["in_scope"] is True


@pytest.mark.parametrize("bad_endpoint", ["roadmap", "questions"])
def test_wire_failure_does_not_fail_graph(monkeypatch, bad_endpoint):
    hidden = decision(1)
    hidden["decision"]["visibility"] = "restricted"
    data = payloads(epics=[epic(101)], decisions=[hidden, decision(2)], questions=[question()])
    if bad_endpoint == "roadmap":
        data["roadmap"]["categories"][0]["epics"][0]["epic"]["title"] = "\ud800"
    else:
        data["questions"]["items"][0]["question"]["blocks"] = {}
    result = build(monkeypatch, data)
    assert {domain for domain, ok in result["coverage"].items() if not ok} == {bad_endpoint}
    assert result["error"] is None and set(result["decisions"]) == {"D-2"}


def test_epic_state_is_register_state(monkeypatch):
    epics = [epic(101), epic(102, state="done"), epic(103, state="dropped"), epic(104, state="future")]
    epics[1]["epic"]["observed"]["open"] = True
    result = build(monkeypatch, payloads(epics=epics))
    assert [e["status"] for e in result["epics"].values()] == ["empty", "closed", "closed", "empty"]


def test_every_edge_uses_structural_identity(monkeypatch):
    e1 = epic(101, items=[item(901), item(801, "pullRequest"), item("D-1", "decision"),
                          item("Q-21", "question"), item("E-31", "expectation")], holds=["D-2"])
    e1["inTheWay"].update(questions=["Q-22"], expectations=["E-32"])
    e2 = epic(102, items=[item(902)])
    e3 = epic(130, milestone="v5.3.0")
    data = payloads(
        epics=[e1, e2, e3],
        decisions=[decision(1), decision(2), decision(3, links=[link(1101, "epic")]),
                   decision(4, links=[link(1101, "issue")]), decision(5, links=[link(901, "issue")]),
                   decision(6, links=[link(801)]), decision(7, links=[link(802)]),
                   decision(8, links=[link(801, direction="blockedBy")])],
        questions=[question(number=21), question(number=22), question({"kind": "decision", "decision": "D-7"},
                                                                    number=23),
                   question(target(1101, "epic"), target(902), target(801, "pullRequest"), number=24)],
        expectations=[expectation(number=31), expectation(number=32),
                      expectation(target(802, "pullRequest"), number=33)],
    )
    prs = {(REPO, 801): live(801, closing=[gh_identity(902)]),
           (REPO, 802): live(802, closing=[gh_identity(1102), gh_identity(902)]),
           (REPO, 803): live(803) | {"title": "Example milestone 101", "body": "Closes #1101"}}
    result = build(monkeypatch, data, prs=prs)
    assert result["gates"]["5.2/testing"]["epics"][:2] == ["R-101", "R-102"]
    assert [result["epics"][identifier]["release"] for identifier in ("R-101", "R-130")] == ["5.2", "5.3"]
    assert [result["prs"][key(i)]["epics"] for i in (801, 802, 803)] == [["R-101"], ["R-102"], []]
    assert [result["decisions"][f"D-{i}"]["epics"] for i in range(1, 9)] == [
        *[["R-101"]] * 6, ["R-102"], [],
    ]
    assert result["prs"][key(801)]["blocked_by"] == ["D-6"]
    assert [row["epics"] for row in result["questions"].values()] == [
        ["R-101"], ["R-101"], ["R-102"], ["R-101", "R-102"],
    ]
    assert [row["epics"] for row in result["expectations"].values()] == [["R-101"], ["R-101"], ["R-102"]]


def test_stack_scope_cycles_and_forks(monkeypatch):
    prs = {(REPO, p["number"]): p for p in [
        live(1, head="topic"), live(2, head="another", base="topic"), live(3, base="another"),
        live(4, head="cycle-a", base="cycle-b"), live(5, head="cycle-b", base="cycle-a"),
        live(6, head="fork", fork=True), live(7, base="fork"),
        live(8, head="release-branch", base="elsewhere", fork=True),
        live(9, base="elsewhere", milestone="v5.2.0"),
    ]}
    external = item(770, "pullRequest")
    external["item"]["repo"] = "example-org/specs"
    data = payloads(epics=[epic(101, items=[*[item(i, "pullRequest") for i in (4, 5, 7, 8)], external])])
    result = build(monkeypatch, data, prs=prs)
    actual = result["prs"]
    assert {p["number"] for p in actual.values() if p["in_release"] is True} == {1, 2, 3, 6, 9}
    assert [actual[key(i)]["children"] for i in (1, 2, 4, 5, 6, 8)] == [2, 1, 1, 1, 0, 0]
    assert actual["example-org/specs#770"]["hygiene"] is None


def test_pr_absence_is_not_merge_and_failed_repo_uses_seen(monkeypatch):
    data = payloads(epics=[epic(101, items=[item(801, "pullRequest"), item(802, "pullRequest"),
                                            item(803, "pullRequest")])],
                    decisions=[decision(1, links=[link(802), link(803), link(804, state="merged")])])
    prs = {(REPO, i): live(i) for i in (802, 803)}
    result = build(monkeypatch, data, prs=prs)
    assert result["prs"][key(801)]["open"] is False
    assert result["prs"][key(801)]["outcome"] is None and result["prs"][key(801)]["closed_at"] is None
    assert result["epics"]["R-101"]["closed_other"] == 1
    assert result["decisions"]["D-1"]["blocks_prs"] == [key(802), key(803)]
    assert not result["delta"]["merged"]
    fallback = build(monkeypatch, data, prs={}, errors={REPO: "Unavailable"})
    assert fallback["prs"][key(801)]["open"] is True and fallback["prs"][key(801)]["in_release"] is None
    assert fallback["prs"][key(804)]["outcome"] == "merged"


@pytest.mark.parametrize(("state", "day", "ids", "epic_state", "due", "unread"), [
    ("unread", "2026-12-15", ["R-101"], "open", None, True),
    ("no_scope", "2026-12-15", [], "open", None, False),
    ("overdue", "2026-12-15", ["R-101"], "open", None, False),
    ("uncertain", "2026-12-15", ["R-101"], "open", None, False),
    ("closed", "2026-12-15", ["R-101"], "done", None, False),
    ("missing", "2026-12-15", ["R-102"], "open", None, False),
    ("undated", None, ["R-101"], "open", None, False),
    ("deferred", "2026-12-15", ["R-101"], "open", "2027-02-01", False),
    ("due_today", "2026-12-21", ["R-101"], "open", None, False),
    ("upcoming", "2027-01-15", ["R-101"], "open", None, False),
])
def test_gate_states(monkeypatch, state, day, ids, epic_state, due, unread):
    cfg = config()
    cfg.overlay["gates"]["5.2/testing"].update(target_date=day, epics=ids)
    data = payloads(epics=[epic(101, state=epic_state)],
                    expectations=[expectation(target(1101, "epic"), due=due)] if due else [])
    if unread:
        data["roadmap"] = {}
    if state == "uncertain":
        data["expectations"] = {}
    gate = build(monkeypatch, data, cfg=cfg)["gates"]["5.2/testing"]
    assert gate["state"] == state
    assert gate["missing_epics"] == (["R-102"] if state == "missing" else [])
    if state == "deferred":
        assert gate["until"] == due and (gate["days"] is None or gate["days"] >= 0)


@pytest.mark.parametrize(("state", "due", "expected", "overdue"), [
    ("agreed", "2026-12-20", "2026-12-20", True),
    ("agreed", "2027-02-01", "2027-02-01", False),
    ("delivered", "2027-02-01", "2027-02-01", False),
    ("proposed", "2026-12-20", "2027-01-15", False),
])
def test_expectation_override(monkeypatch, state, due, expected, overdue):
    data = payloads(epics=[epic(110)], expectations=[expectation(target(1110, "epic"), due=due, state=state)])
    result = build(monkeypatch, data)
    assert result["epics"]["R-110"]["due"] == expected
    assert result["epics"]["R-110"]["overdue"] is overdue
    assert result["gates"]["5.2/release"]["state"] == "upcoming"


@pytest.mark.parametrize("edge", ["item", "about", "hidden"])
def test_expectation_uncertainty_covers_all_possible_links(monkeypatch, edge):
    e = epic(101, items=[item("E-31", "expectation")] if edge == "item" else [])
    if edge == "hidden":
        e["inTheWay"]["expectations"] = ["E-31"]
    data = payloads(epics=[e, epic(110)],
                    expectations=[] if edge == "hidden" else
                        [expectation(target(1101, "epic")) if edge == "about" else expectation()])
    if edge != "hidden":
        assert build(monkeypatch, data)["gates"]["5.2/testing"]["state"] == "deferred"
        data["expectations"]["items"] = ["malformed"]
    result = build(monkeypatch, data)
    assert result["gates"]["5.2/testing"]["state"] == "uncertain"
    assert result["epics"]["R-101"]["due_uncertain"] and not result["epics"]["R-101"]["overdue"]
    assert result["epics"]["R-110"]["due_uncertain"] == (edge != "hidden")


@pytest.mark.parametrize(("actor", "login"), [
    ({"kind": "person", "login": "dev-n"}, "dev-n"),
    ({"kind": "team", "team": "Sample group", "answers": "lead-n"}, "lead-n"),
    ({"kind": "team", "team": "Sample group", "answers": "not a login"}, None),
    ({"kind": "person", "login": ""}, None),
])
def test_actor_projection(monkeypatch, actor, login):
    data = payloads(expectations=[expectation(actor=actor)], questions=[question()], decisions=[decision(1)])
    data["questions"]["items"][0]["waitsOn"] = "@invalid"
    data["decisions"]["items"][0]["decision"]["decider"] = "Invalid login"
    result = build(monkeypatch, data)
    assert result["expectations"]["E-31"]["expected_login"] == login
    assert result["questions"]["Q-21"]["waits_on"] is result["decisions"]["D-1"]["decider"] is None
    assert "Sample group" not in repr(result)


INPUTS = {
    "decide": {"decisions"}, "answer": {"questions"}, "deliver": {"expectations"}, "re-date": {"roadmap"},
    "close-out": {"roadmap", "decisions", "questions", "expectations", "github"}, "track": {"roadmap", "github"},
    "unblock-review": {"decisions", "github", "hygiene"}, "follow-up": set(),
    **dict.fromkeys(("review", "author-fix", "land", "stale", "hygiene"),
                    {"roadmap", "decisions", "github", "hygiene"}),
}
COVERAGE = set().union(*INPUTS.values())


@pytest.mark.parametrize("missing", [None, *sorted(COVERAGE)])
def test_each_kind_checks_each_required_source(missing):
    assert graph.KIND_INPUTS.keys() == INPUTS.keys()
    for kind, deps in INPUTS.items():
        assert graph.available(kind, {field: field != missing for field in COVERAGE}) == (missing not in deps)


@pytest.mark.parametrize("missing", [
    {"hygiene"}, {"roadmap"}, {"roadmap", "hygiene"}, {"roadmap", "decisions", "questions", "expectations"},
    {"roadmap", "decisions", "questions", "expectations", "hygiene"}, {"decisions"}, {"questions"},
    {"expectations"}, {"github"},
])
def test_graph_under_coverage_outages(monkeypatch, missing):
    _, data, prs, feed = world()
    errors = {"project": "Unavailable", "epic_links": "Unavailable"}
    for name in missing & set(data):
        data[name] = {}
    if "github" in missing:
        errors[REPO] = "Unavailable"
        prs = {}
    if "hygiene" in missing:
        feed.available = False
        assert feed.prs
    result = build(monkeypatch, data, prs=prs, feed=feed, errors=errors)
    assert {name for name in COVERAGE if not result["coverage"][name]} == missing
    assert {kind for kind in INPUTS if graph.available(kind, result["coverage"])} == {
        kind for kind, deps in INPUTS.items() if not deps & missing
    }
    for name in missing & {"decisions", "questions", "expectations"}:
        assert result[name] == {}
    if "hygiene" in missing:
        assert all(pr["hygiene"] is None for pr in result["prs"].values())
    if "roadmap" in missing:
        assert not result["epics"]
        assert all(gate["state"] == "unread" for gate in result["gates"].values())
        if "decisions" not in missing:
            assert result["decisions"]["D-14"]["in_scope"] is True


def test_effective_feed_expiry_uses_oldest_repository_and_preserves_input(monkeypatch):
    _, _, _, feed = world()
    feed.repo_data[REPO]["data_as_of"] = isoformat(NOW - timedelta(hours=2, minutes=59))
    result = build(monkeypatch, feed=feed)
    original = deepcopy(result)
    assert graph.effective(result, NOW)["coverage"]["hygiene"] is True
    aged = graph.effective(result, NOW + timedelta(minutes=2))
    assert aged["hygiene"]["code"] == "expired" and not aged["coverage"]["hygiene"]
    assert all(pr["hygiene"] is None for pr in aged["prs"].values())
    assert result == original
    feed.endpoint_timestamps["repos"] = None
    feed.available = False
    missing = build(monkeypatch, feed=feed)
    assert missing["hygiene"]["oldest_at"] is None
    assert graph.effective(missing, NOW + timedelta(minutes=1)) == missing


@pytest.mark.parametrize("age", [timedelta(hours=3, seconds=1), -timedelta(seconds=1)])
def test_effective_unread_projection(monkeypatch, age):
    cfg, data, _, _ = world()
    for row in data["roadmap"]["categories"][0]["epics"]:
        if row["epic"]["id"] in {"R-110", "R-111"}:
            row["epic"]["state"]["state"] = "done"
    cfg.overlay["gates"]["5.2/testing"]["epics"].append("R-999")
    graph_data = build(monkeypatch, data, cfg=cfg)
    graph_data["delta"]["opened"] = ["D-12"]
    graph_data["action_days"] = {"decide:D-12": 2}
    original = deepcopy(graph_data)
    assert graph_data["gates"]["5.2/release"]["state"] == "closed"
    assert graph_data["gates"]["5.2/testing"]["state"] == "overdue"
    aged = graph.effective(graph_data, NOW + age)
    expected = graph.failed_graph(cfg, NOW, None)
    expected["register"] = graph_data["register"] | {"fetched_at": None, "ignored_items": 0}
    expected["hygiene"] = graph_data["hygiene"] | {"code": "snapshot_old"}
    assert aged == expected
    assert not any(aged["coverage"].values())
    assert aged["gates"]["5.2/testing"]["missing_epics"] == []
    assert graph_data == original


def history_entry(old):
    return {"schema_version": 1, "team": old["team"], "date": old["today"],
            "last_ok_at": old["generated_at"],
            "baseline": {"generated_at": old["generated_at"], "graph": old},
            "days": {"generated_at": old["generated_at"], "release": old["release"]["id"],
                     "values": {"decide:D-1": 3}}}


@pytest.mark.parametrize("broken", ["team", "date", "inner team", "inner time", "part time", "map", "decision",
                                    "days 0", "days -1", "days true", "days string", "last_ok_at"])
def test_history_validates_each_part(monkeypatch, broken):
    old = build(monkeypatch, now=NOW - timedelta(days=1))
    current = build(monkeypatch)
    current["register"]["last_ok_at"] = None
    entry = history_entry(old)
    if broken == "team":
        entry["team"] = "other"
    elif broken == "date":
        entry["date"] = current["today"]
    elif broken == "inner team":
        old["team"] = "other"
    elif broken == "inner time":
        old["generated_at"] = STAMP
    elif broken == "part time":
        entry["baseline"]["generated_at"] = STAMP
    elif broken == "map":
        old["issues"] = []
    elif broken == "decision":
        old["decisions"]["D-1"]["in_scope"] = 1
    elif broken == "last_ok_at":
        entry["last_ok_at"] = "invalid"
    else:
        entry["days"]["values"] = {"sample": {"days 0": 0, "days -1": -1, "days true": True, "days string": "3"}[broken]}
    merged = graph.with_history(current, {old["today"]: entry})
    if broken in {"team", "date", "inner team", "inner time", "part time", "map", "decision"}:
        assert merged["delta"]["baseline_at"] is None
    else:
        assert merged["delta"]["baseline_at"] == entry["baseline"]["generated_at"]
    assert merged["register"]["last_ok_at"] == (
        None if broken in {"team", "date", "last_ok_at"} else entry["last_ok_at"]
    )
    if broken.startswith("days"):
        assert graph.valid_history_parts(entry, old["today"], current["team"], NOW).get("days") is None
    assert merged["action_days"] == {}
    if broken == "last_ok_at":
        assert graph.valid_history_parts(entry, old["today"], current["team"], NOW)["baseline"] == entry["baseline"]
    elif broken not in {"team", "date"} and not broken.startswith("days"):
        assert graph.valid_history_parts(entry, old["today"], current["team"], NOW)["days"] == entry["days"]


def test_delta_uses_only_known_openings_closings_and_pr_outcomes(monkeypatch):
    old = build(monkeypatch, now=NOW - timedelta(days=2))
    now_data = payloads(epics=[epic(101, items=[item(11, "pullRequest", "merged"),
                                                item(12, "pullRequest", "closed"),
                                                item(13, "pullRequest")], holds=["D-31"])],
                        decisions=[decision(31, age=1)])
    current = build(monkeypatch, now_data, prs={})
    history = {old["today"]: history_entry(old)}
    result = graph.with_history(current, history)
    assert result["delta"]["opened"] == ["D-31"]
    assert "D-12" in result["delta"]["closed"]
    assert result["delta"]["merged"] == [key(11)] and result["delta"]["dropped"] == [key(12)]
    now_data["decisions"] = {}
    assert graph.with_history(build(monkeypatch, now_data, prs={}), history)["delta"]["closed"] == []


class OfflineGitHub:
    def project(self, *args):
        return {"id": "example-project"}

    def fields(self, *args):
        return []

    project_items = subissues = fields

    def issues(self, *args):
        return [gh_identity(1101) | {"body": "<!-- dash-roadmap-epic: platform/5.2/sample -->",
                                     "title": "Sample epic", "authorAssociation": "OWNER"}]

    def open_prs(self, repo):
        return [live(801, closing=[gh_identity(1101)]) | {"body": "", "mergeable": "MERGEABLE", "reviewDecision": "APPROVED"}]


def run_sync(monkeypatch, state, data, now=NOW, *, hygiene_ok=True):
    cfg, _, _, feed = world()
    gates = {gate["name"]: {field: gate[field] for field in ("name", "target_date", "blocking", "release")}
             for gate in cfg.overlay["gates"].values()}
    cfg = replace(cfg, github=cfg.github | {"org": "example-org", "project_number": 33,
                                          "trusted_author_associations": ["OWNER"]},
                  pr_hygiene=cfg.pr_hygiene | {"dashboard_url": "https://hygiene.example.invalid/"},
                  gates=gates, project_fields={"status": "Status", "release_gate": "Gate", "health": "Health",
                                               "pr_hygiene_summary": "Summary"},
                  status_mapping={"done": ["Done"], "ignored": ["Ignored"], "todo": ["Todo"],
                                  "in_review": ["Review"], "in_progress": ["In progress"]},
                  epics={"5.2/sample": {"key": "5.2/sample", "title": "Sample epic", "release": "5.2",
                                       "gate": "Testing", "owners": ["dev-b"]}})
    feed.available = hygiene_ok
    register, _ = read(monkeypatch, data)
    monkeypatch.setattr(sync, "read_register", lambda *args, **kwargs: register)
    result = sync.sync(cfg, state, OfflineGitHub(), hygiene_reader=lambda *args, **kwargs: feed, now=now)
    return result, cfg


def test_history_independent_writes_and_first_day_last_success(monkeypatch, state):
    first = payloads()
    first["roadmap"] = {}
    run_sync(monkeypatch, state, first)
    path = f"graph-history/{NOW.date()}.json"
    assert "baseline" not in state.read_json(path)
    assert state.read_json(path)["days"]["generated_at"] == STAMP
    afternoon = NOW + timedelta(hours=6)
    run_sync(monkeypatch, state, payloads(), afternoon, hygiene_ok=False)
    morning_success = state.read_json(path)
    assert morning_success["last_ok_at"] == isoformat(afternoon)
    assert morning_success["baseline"]["graph"]["coverage"]["hygiene"] is False
    run_sync(monkeypatch, state, first, afternoon + timedelta(hours=1))
    after_failure = state.read_json(path)
    assert after_failure["baseline"] == morning_success["baseline"]
    assert after_failure["last_ok_at"] == morning_success["last_ok_at"]
    assert state.read_json(sync.SNAPSHOT)["graph"]["register"]["last_ok_at"] == isoformat(afternoon)
    tomorrow = NOW + timedelta(days=1)
    run_sync(monkeypatch, state, payloads(), tomorrow)
    assert state.read_json(sync.SNAPSHOT)["graph"]["delta"]["baseline_at"] == isoformat(afternoon)
    third = payloads()
    third["decisions"] = {}
    later = tomorrow + timedelta(hours=1)
    run_sync(monkeypatch, state, third, later)
    assert state.read_json(sync.SNAPSHOT)["graph"]["register"]["last_ok_at"] == isoformat(later)
    assert state.read_json(sync.SNAPSHOT)["graph"]["delta"]["baseline_at"] is None


def drift_and_digest(state, cfg):
    snapshot = load_snapshot(state, cfg.team, cfg)
    finding = {"classification": "slipping", "summary": "Sample review is taking longer",
               "recommended_action": "Check the sample review",
               "citations": [{"type": "snapshot", "pr_key": key(801), "stage": "ready-for-human", "age_hours": 42}]}
    candidate = {"schema_version": 1, "team": cfg.team, "snapshot_generated_at": STAMP, "findings": [finding]}
    state.write_json("candidate.json", candidate)
    report = run_drift(snapshot, state, folder="sample-folder", input_report="candidate.json", now=NOW)
    assert report["findings"] == 1 and report["rejected_findings"] == []
    digest = render(snapshot, dashboard_url=cfg.pr_hygiene["dashboard_url"],
                    drift=load_verified_drift(snapshot, state, "sample-folder"))
    assert "Sample review is taking longer" in digest
    return report, state.read_bytes("drift-report.json"), digest


@pytest.mark.parametrize("v2", ["success", "bad endpoint", "builder raises", "ranking raises", "unencodable"])
def test_v1_end_to_end_isolation(monkeypatch, tmp_path, v2):
    reference = StateGuard(tmp_path / "reference", "platform")
    actual = StateGuard(tmp_path / "actual", "platform")
    data = payloads(epics=[epic(101, items=[item(801, "pullRequest")])])
    with monkeypatch.context() as patch:
        patch.setattr(sync, "graph_section", lambda *args, **kwargs: None)
        run_sync(patch, reference, data, NOW - timedelta(hours=1))
        reference_result, cfg = run_sync(patch, reference, data)
    run_sync(monkeypatch, actual, data, NOW - timedelta(hours=1))
    path = f"graph-history/{NOW.date()}.json"
    before = actual.read_json(path)
    build_graph = sync.build_graph

    def broken_builder(*args, **kwargs):
        if v2 == "builder raises":
            raise RuntimeError("Synthetic failure")
        return build_graph(*args, **kwargs) | {"unencodable": "\ud800"}

    if v2 in {"builder raises", "unencodable"}:
        monkeypatch.setattr(sync, "build_graph", broken_builder)
    if v2 == "ranking raises":
        def broken_candidates(*args):
            raise RuntimeError("Synthetic ranking failure")

        monkeypatch.setattr(actions, "candidates", broken_candidates)
    if v2 == "bad endpoint":
        data["questions"] = {}
    actual_result, _ = run_sync(monkeypatch, actual, data)
    graph_data = actual.read_json(sync.SNAPSHOT)["graph"]
    baseline = reference.read_json(sync.SNAPSHOT)
    baseline.pop("graph", None)
    snapshot = actual.read_json(sync.SNAPSHOT)
    snapshot.pop("graph")
    assert snapshot == baseline
    assert drift_and_digest(actual, cfg) == drift_and_digest(reference, cfg)
    v1_archive = f"history/{NOW.date()}.json"
    assert actual.read_bytes(v1_archive) == reference.read_bytes(v1_archive)
    assert "graph" not in actual.read_json(v1_archive)
    counts = sync_summary(actual_result)
    prior_counts = sync_summary(reference_result)
    assert {k: v for k, v in counts.items() if not k.startswith("graph_") and k != "register_available"} == {
        k: v for k, v in prior_counts.items() if not k.startswith("graph_") and k != "register_available"
    }
    if v2 in {"builder raises", "ranking raises", "unencodable"}:
        assert graph_data["error"] == "graph_invalid"
        archived = actual.read_json(path)
        assert archived["baseline"] == before["baseline"]
        assert archived["last_ok_at"] == before["last_ok_at"]
        assert archived["days"]["values"] == before["days"]["values"] == graph_data["action_days"]
        assert before["days"]["values"]
        assert [actual_result[key] for key in ("actions_p0", "actions_p1", "actions_p2")] == [0, 0, 0]
        assert counts["graph_epics"] == counts["graph_prs"] == counts["graph_linked_prs"] == 0
        assert counts["register_available"] is False
    else:
        assert graph_data["error"] is None and counts["register_available"] is True
        assert graph_data["coverage"]["questions"] == (v2 == "success")
        assert counts["graph_epics"] == counts["graph_prs"] == counts["graph_linked_prs"] == 1


@pytest.mark.parametrize("failure", ["lock", "unsafe", "publish", "graph history"])
def test_publish_boundaries(monkeypatch, state, failure):
    if failure == "lock":
        def refuse(*args):
            raise OSError("Synthetic lock error")
        monkeypatch.setattr(state, "lock", refuse)
    elif failure == "unsafe":
        def refuse(*args):
            raise UnsafeStatePathError("Synthetic unsafe path")
        monkeypatch.setattr(state, "validate", refuse)
    else:
        original = state.write_json

        def write(path, value):
            if (failure == "graph history" and path.startswith("graph-history/")) or path == sync.SNAPSHOT and failure == "publish":
                raise OSError("Synthetic write error")
            return original(path, value)
        monkeypatch.setattr(state, "write_json", write)

    if failure == "graph history":
        result, _ = run_sync(monkeypatch, state, payloads())
        assert "graph_history_failed" in result["warnings"]
        assert state.read_json(sync.SNAPSHOT)["graph"]["error"] is None
    else:
        with pytest.raises(UnsafeStatePathError if failure == "unsafe" else OSError):
            run_sync(monkeypatch, state, payloads())
        assert not (state.team_root / sync.SNAPSHOT).exists()


def test_overlay_validation_and_bootstrap_isolation(platform):
    data = {"schema_version": 1, "team": "platform", "active_release": "1", "active_gates": ["Sample"],
            "releases": [{"id": "1", "milestone": "v1", "theme": "Example", "target_date": "2027-05-10",
                          "lead": "lead-a", "gates": [
                              {"name": "Sample", "label": "Core 1", "target_date": None, "blocking": True,
                               "epics": ["R-101"]},
                              {"name": "Later (draft)", "target_date": None, "blocking": False}]}],
            "epics": [], "pr_overrides": {}}
    releases, gates, _, _, overlay = validate_releases(data, {"status_mapping": {}, "github": {"repos": {}}})
    assert overlay["gates"]["1/later-draft"]["label"] == "Later (draft)"
    assert overlay["gates"]["1/core-1"]["active"] is True
    assert "lead" not in releases["1"] and all(
        not ({"epics", "label"} & gate.keys()) for gate in [*gates.values(), *releases["1"]["gates"]]
    )
    legacy = replace(platform, releases=releases, gates=gates)
    assert milestone_actions(legacy, {}, True) == milestone_actions(replace(legacy, overlay=overlay), {}, True)
    data["releases"][0]["gates"][1]["label"] = "Core-1"
    with pytest.raises(ConfigError):
        validate_releases(data, {"status_mapping": {}, "github": {"repos": {}}})


def test_shipped_active_gate_membership(platform):
    gates = [gate for gate in platform.overlay["gates"].values() if gate["release"] == "5.2"]
    assert len(gates) == 5
    active = {gate["label"]: gate for gate in gates if gate["active"]}
    assert {name: set(gate["epics"]) for name, gate in active.items()} == {
        "Testing": {f"R-{n}" for n in (1, 2, 3, 13, 14, 15, 16, 17, 18)},
        "Release": {f"R-{n}" for n in (10, 12, 25, 32)},
    }
    assert active["Release"]["target_date"] == "2027-01-15"
    assert platform.releases["5.2"]["target_date"] == "2026-12-15"


def test_graph_history_uses_guarded_paths(monkeypatch, state, tmp_path):
    state.write_json("backups/sample.json", {})
    outside = tmp_path / "outside"
    outside.mkdir()
    (state.team_root / "graph-history").symlink_to(outside, target_is_directory=True)
    result, _ = run_sync(monkeypatch, state, payloads())
    assert result["warnings"].count("graph_history_failed") == 1
    assert not list(outside.iterdir())
    assert state.read_json(sync.SNAPSHOT)["graph"]["coverage"]["roadmap"] is True


def test_history_falls_back_to_previous_state_without_archive(monkeypatch, state):
    run_sync(monkeypatch, state, payloads())
    state.unlink(f"graph-history/{NOW.date()}.json")
    data = payloads()
    data["roadmap"] = {}
    run_sync(monkeypatch, state, data, NOW + timedelta(minutes=1))
    assert state.read_json(sync.SNAPSHOT)["graph"]["register"]["last_ok_at"] == STAMP


def test_baseline_age_and_release(monkeypatch):
    current = build(monkeypatch)
    eligible = build(monkeypatch, now=NOW - timedelta(days=14))
    too_old = build(monkeypatch, now=NOW - timedelta(days=15))
    different_release = build(monkeypatch, now=NOW - timedelta(days=1))
    different_release["release"]["id"] = "5.3"
    history = {row["today"]: history_entry(row) for row in (eligible, too_old, different_release)}
    assert graph.with_history(current, history)["delta"]["baseline_at"] == eligible["generated_at"]
    del history[eligible["today"]]
    assert graph.with_history(current, history)["delta"]["baseline_at"] is None


def test_hygiene_uses_all_configured_repository_dates(monkeypatch):
    cfg, data, prs, feed = world()
    secondary = "example-org/other"
    cfg.repos[secondary] = {}
    feed.repo_data[secondary] = {"data_as_of": isoformat(NOW - timedelta(hours=2, minutes=59))}
    feed.prs[REPO, 801]["asks"][0]["new_field"] = "Sample metadata"
    result = build(monkeypatch, data, cfg=cfg, prs=prs, feed=feed)
    assert result["hygiene"]["oldest_at"] == feed.repo_data[secondary]["data_as_of"]
    assert result["prs"][key(801)]["hygiene"]["asks"] == [{"area": "core", "approvers": ["decider-e", "lead-a"]}]
    assert graph.effective(result, NOW + timedelta(minutes=2))["coverage"]["hygiene"] is False
    feed.repo_data.clear()
    result = build(monkeypatch, data, cfg=cfg, prs=prs, feed=feed)
    assert result["hygiene"]["oldest_at"] is None
    assert graph.effective(result, NOW)["hygiene"]["code"] == "unavailable"
