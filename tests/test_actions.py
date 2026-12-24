from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from random import Random

import pytest
from graph_fixture import (
    NOW,
    REPO,
    STAMP,
    decision,
    epic,
    expectation,
    item,
    key,
    link,
    payloads,
    question,
    shuffled_maps,
    target,
)
from test_graph import OfflineGitHub, build, run_sync

from dash_roadmap import actions, graph, sync
from dash_roadmap.actions import Action
from dash_roadmap.config import LOGIN
from dash_roadmap.github_client import IncompleteReadError
from dash_roadmap.pr_hygiene import isoformat


def area_id(area, login):
    return "unblock-review:area:" + sha256(f"{REPO}\0{area}\0{login}".encode()).hexdigest()[:12]


def indexed(rows):
    return {row.action_id: row for row in rows}


@pytest.fixture
def sample(monkeypatch):
    return graph.effective(build(monkeypatch), NOW)


def test_golden_order_and_shuffled_input_maps(sample):
    def scores(rows):
        return [(row.action_id, row.cls, row.leverage, row.severity, row.age_hours) for row in rows]

    golden = [
        ("re-date:gate:5.2/testing", 0, 6, 3, 144),
        ("decide:D-13", 0, 3, 2, 7),
        ("decide:D-12", 0, 2, 1, 8),
        (f"review:{key(801)}", 0, 1, 2, 42),
        ("decide:D-14", 0, 1, 2, 6),
        (area_id("storage", "rev-d"), 1, 4, 2, 60),
        ("track:author:dev-f", 1, 3, 1, None),
        ("decide:batch:decider-e:P2:R-101", 2, 0, 1, 48),
        ("decide:batch:decider-e:P2:other", 2, 0, 1, 48),
        ("close-out:batch:lead-a:P2:other", 2, 0, 0, None),
        ("hygiene:release:5.2", 2, 0, 0, None),
    ]
    original = deepcopy(sample)
    ranked = actions.rank(sample)
    assert scores(ranked) == golden
    assert scores(row for row in actions.prebatch(sample) if row.cls == 3) == [
        ("decide:D-15", 3, 1, 2, 48)
    ]
    rows = indexed(ranked)
    assert [row.target for row in rows[golden[7][0]].members] == [f"D-{n}" for n in range(1, 6)]
    assert set(row.target for row in rows[golden[8][0]].members) == {f"D-{n}" for n in range(6, 12)}
    assert [row.target for row in rows[golden[9][0]].members] == ["R-103", "R-104", "R-105"]
    assert rows[golden[5][0]].refs == tuple(key(n) for n in range(810, 814))
    assert rows[golden[6][0]].refs == tuple(key(n) for n in range(820, 823))
    assert rows[golden[10][0]].refs == (key(814), key(815))
    rng = Random(5821)
    for _ in range(200):
        assert actions.rank(shuffled_maps(sample, rng)) == ranked
    assert sample == original


def test_decision_precedence_and_last_item(sample):
    row = sample["decisions"]["D-12"]
    row.update(blocks_prs=[], decider="someone[bot]", frees_issues=2, frees_next_steps=3)

    def lookup():
        return indexed(actions.candidates(sample))["decide:D-12"]

    assert (lookup().actors, lookup().cls, lookup().leverage) == (("lead-a",), 1, 7)
    sample["epics"]["R-110"]["complete"] = False
    assert (lookup().cls, lookup().leverage) == (2, 6)
    row["status"] = "done"
    assert "decide:D-12" not in indexed(actions.candidates(sample))


@pytest.mark.parametrize(("engine", "lateness", "kind", "severity"), [
    ("ready-for-human", "late", "review", 2),
    ("waiting-author", "late", "author-fix", 2),
    ("waiting-self-review", "very-late", "author-fix", 3),
    ("ready-to-merge", "ok", "land", 1),
    ("waiting-self-review", "ok", None, None),
    ("not-governed", "very-late", None, None),
    ("waiting-bots", "very-late", None, None),
    ("waiting-build", "very-late", None, None),
    ("too-many-open-prs", "very-late", None, None),
    ("configuration-error", "very-late", None, None),
    ("future-stage", "very-late", None, None),
    (None, "very-late", None, None),
])
def test_pr_kinds_and_fallbacks(sample, engine, lateness, kind, severity):
    pr = sample["prs"][key(801)]
    pr.update(author="unknown[bot]", closes=[key(902), key(903)], children=4)
    pr["hygiene"].update(engine_state=engine, lateness=lateness, asks=[{"area": "core", "approvers": ["bad!"]}])
    rows = [row for row in actions.candidates(sample) if row.target == key(801)]
    if kind is None:
        assert rows == []
    else:
        row, = rows
        assert (row.kind, row.actors, row.leverage, row.severity, row.age_hours) == (
            kind, ("lead-a",), 7, severity, 42,
        )
        assert row.epic == "R-102"
        pr["draft"] = True
        assert row.action_id not in indexed(actions.candidates(sample))


def test_question_and_expectation_targets_severity_and_fallbacks(monkeypatch):
    ask = question(target(902), target(903), target(904), target(1111, "epic"))
    ask["waitsOn"] = "bad[bot]"
    deliver = expectation(target(902), target(903), due="2026-12-20")
    future = expectation(target(902), number=32, due="2026-12-25")
    near = expectation(target(902), number=33, due="2026-12-24")
    anchorless = epic(109)
    anchorless["epic"]["anchor"] = None
    data = payloads(epics=[epic(111, items=[item(902), item(903), item(904, state="completed")]), anchorless],
                    questions=[ask], expectations=[deliver, future, near])
    sample = graph.effective(build(monkeypatch, data), NOW)
    rows = indexed(actions.candidates(sample))
    answer = rows["answer:Q-21"]
    assert (answer.actors, answer.cls, answer.severity, answer.leverage, answer.age_hours) == (
        ("lead-a",), 1, 2, 3, 0,
    )
    soon = rows["deliver:E-33"]
    assert (soon.actors, soon.cls, soon.severity, soon.leverage, soon.age_hours) == (("dev-sample",), 1, 2, 1, 0)
    overdue = rows["deliver:E-31"]
    assert (overdue.actors, overdue.cls, overdue.severity, overdue.leverage, overdue.age_hours) == (
        ("dev-sample",), 0, 3, 2, 24,
    )
    assert "deliver:E-32" not in rows
    sample["expectations"]["E-31"].update(waits_on="sample-waiter")
    sample["expectations"]["E-33"].update(waits_on="bad[bot]", expected_login=None)
    sample["questions"]["Q-21"].update(overdue=False, blocks=[])
    rows = indexed(actions.candidates(sample))
    assert rows["deliver:E-31"].actors == ("sample-waiter",)
    assert rows["deliver:E-33"].actors == ("lead-a",)
    assert (rows["answer:Q-21"].cls, rows["answer:Q-21"].severity, rows["answer:Q-21"].leverage) == (2, 1, 1)


def test_gate_and_close_out_candidates(sample):
    testing = sample["gates"]["5.2/testing"]
    testing.update(state="undated", days=None)
    rows = indexed(actions.candidates(sample))
    redate = rows["re-date:gate:5.2/testing"]
    assert (redate.actors, redate.cls, redate.severity, redate.leverage, redate.age_hours) == (
        ("lead-a",), 1, 1, 6, None,
    )
    close = rows["close-out:R-103"]
    assert (close.actors, close.cls, close.severity, close.leverage) == (("lead-a",), 2, 0, 0)
    testing["blocking"] = False
    sample["epics"]["R-103"]["status"] = "unverified"
    rows = indexed(actions.candidates(sample))
    assert "re-date:gate:5.2/testing" not in rows and "close-out:R-103" not in rows


def test_idle_exact_elapsed_time_and_hygiene(sample):
    since = NOW - timedelta(days=14)
    pr = sample["prs"][key(801)]
    pr["hygiene"]["since"] = isoformat(since)
    assert indexed(actions.prebatch(sample))[f"review:{key(801)}"].age_hours == 336
    pr["hygiene"]["since"] = isoformat(since - timedelta(seconds=1))
    rows = indexed(actions.prebatch(sample))
    assert f"review:{key(801)}" not in rows
    stale = rows["stale:author:dev-b"]
    assert (stale.actors, stale.refs, stale.cls, stale.leverage, stale.age_hours) == (
        ("dev-b",), (key(801),), 2, 0, None,
    )
    just_before = since - timedelta(seconds=1)
    pr["hygiene"]["since"] = just_before.strftime("%Y-%m-%dT%H:%M:%S.999999999Z")
    assert actions.stage_age(STAMP, pr["hygiene"]["since"]) == 336
    assert "stale:author:dev-b" in indexed(actions.prebatch(sample))


@pytest.mark.parametrize(("total", "idle"), [(3, 3), (4, 2)])
def test_idle_sole_approver_prs_do_not_create_an_unblock(sample, total, idle):
    for i, number in enumerate(range(810, 814)):
        pr = sample["prs"][key(number)]
        if i >= total:
            del sample["prs"][key(number)]
            continue
        pr["epics"] = ["R-102"]
        if i < idle:
            pr["hygiene"]["since"] = isoformat(NOW - timedelta(days=15))
    rows = actions.prebatch(sample)
    assert not any(row.kind == "unblock-review" for row in rows)
    assert {ref for row in rows if row.kind == "stale" for ref in row.refs} == {
        key(n) for n in range(810, 810 + idle)
    }


@pytest.mark.parametrize("since", [None, "malformed", isoformat(NOW + timedelta(seconds=1))])
def test_unknown_stage_age_keeps_review(sample, since):
    sample["prs"][key(801)]["hygiene"]["since"] = since
    assert actions.stage_age(STAMP, since) is None
    assert indexed(actions.prebatch(sample))[f"review:{key(801)}"].age_hours is None


def test_future_register_creation_times_have_no_age(monkeypatch):
    future = isoformat(NOW + timedelta(seconds=1))
    choose = decision(1)
    choose["decision"]["createdAt"] = future
    ask = question(target(901))
    ask["question"]["createdAt"] = future
    data = payloads(epics=[epic(111, holds=["D-1"], items=[item(901)])], decisions=[choose], questions=[ask])
    rows = indexed(actions.prebatch(graph.effective(build(monkeypatch, data), NOW)))
    assert rows["decide:D-1"].age_hours is None
    assert rows["answer:Q-21"].age_hours is None


def test_suppression_only_for_fully_replaced_reviews(sample):
    def ask(area, *logins):
        return {"area": area, "approvers": list(logins)}

    for number in (801, 810, 811, 812, 813, 805):
        sample["prs"][key(number)]["epics"] = ["R-111"]
    sample["epics"]["R-111"]["open"]["prs"] += [key(n) for n in (801, 810, 811, 812, 813)]
    for number in (801, 810, 811, 812, 813):
        sample["prs"][key(number)]["hygiene"]["asks"] = [ask("storage", "REV-D")]
    for number in (801, 810, 811):
        sample["prs"][key(number)]["hygiene"]["asks"].append(ask("sensitive area", "rev-x"))
    sample["prs"][key(801)]["epics"].append("R-102")
    sample["prs"][key(810)]["hygiene"]["objectors"] = ["rev-d", "ReV-X"]
    sample["prs"][key(811)]["hygiene"]["objectors"] = ["someone-else"]
    sample["prs"][key(812)]["hygiene"]["objectors"] = ["bad[bot]"]
    sample["prs"][key(813)]["hygiene"]["asks"] += [ask("lone", "rev-y")]
    sample["prs"][key(805)]["hygiene"]["engine_state"] = "ready-for-human"
    baseline = indexed(actions.prebatch(sample))
    assert baseline[area_id("storage", "rev-d")].leverage == 5
    assert baseline[area_id("sensitive area", "rev-x")].leverage == 3
    assert baseline[f"review:{key(801)}"].cls == 0
    assert f"review:{key(810)}" not in baseline
    assert all(f"review:{key(n)}" in baseline for n in (811, 812, 813))
    assert f"review:{key(805)}" not in baseline
    sample["prs"][key(810)]["hygiene"].update(asks=[], objectors=[])
    assert f"review:{key(810)}" in indexed(actions.prebatch(sample))


def test_canonical_approvers_before_batching(sample):
    for number, logins in [(810, ["Rev-A", "REV-B", "rev-a"]), (811, ["rev-b", "rev-a"]),
                           (812, ["REV-B", "Rev-A"])]:
        pr = sample["prs"][key(number)]
        pr["epics"] = ["R-111"]
        pr["hygiene"].update(asks=[{"area": "core", "approvers": logins}], lateness="late")
    expected = indexed(actions.rank(sample))["review:batch:rev-a+rev-b:P1:R-111"]
    assert expected.actors == ("Rev-A", "REV-B")
    for number in (810, 811, 812):
        sample["prs"][key(number)]["hygiene"]["asks"][0]["approvers"].reverse()
    assert indexed(actions.rank(sample))[expected.action_id] == expected


def test_batch_threshold_epic_split_remainder_and_maxima():
    def row(n, *, epic="R-1", cls=1):
        return Action("decide", f"D-{n}", ("Dev-A",), cls, n % 4, n, n * 2, epic,
                      facts=(("picks_agree", n == 1),))

    assert actions.batch([row(1), row(2)]) == [row(1), row(2)]
    first = [row(n) for n in range(1, 4)]
    remaining = [row(4, epic="R-2"), row(5, epic="R-2"), row(6, epic="R-3")]
    p0 = [row(n, cls=0) for n in range(7, 10)]
    rows = indexed(actions.batch(first + remaining + p0))
    primary = rows["decide:batch:dev-a:P1:R-1"]
    assert [member.target for member in primary.members] == ["D-1", "D-3", "D-2"]
    assert (primary.severity, primary.leverage, primary.age_hours, primary.epic) == (3, 3, 6, "R-1")
    assert rows["decide:batch:dev-a:P1:other"].members == tuple(reversed(remaining))
    assert all(rows[member.action_id] == member for member in p0)
    assert actions.action_day(primary, {m.action_id: n for m, n in zip(primary.members, (4, 2, 3))}) == 2
    assert actions.action_day(primary, {"decide:D-1": 4, "decide:D-3": 2}) is None
    assert actions.action_day(primary, {"decide:D-1": 4, "decide:D-3": 1, "decide:D-2": 2}) is None


def test_action_day_displays_retained_p2_count_and_excludes_signal_rows():
    decision_row = Action("decide", "D-1", ("dev-a",), 2, 1, 0)
    follow_up = Action("follow-up", "signal:sample", ("dev-a",), 2, 1, 0)
    inferred_track = Action("track", "signal:sample", ("dev-a",), 1, 1, 1, inferred=True)
    assert actions.action_day(decision_row, {decision_row.action_id: 2}) == 2
    assert actions.action_day(decision_row, {decision_row.action_id: 1}) is None
    assert actions.action_day(follow_up, {follow_up.action_id: 2}) is None
    assert actions.action_day(inferred_track, {inferred_track.action_id: 2}) is None


def test_unknown_authors_and_busiest_ties(sample):
    for number in (820, 821, 822):
        sample["prs"][key(number)]["author"] = "unknown[bot]"
    for number in (801, 814):
        pr = sample["prs"][key(number)]
        pr["author"] = None
        pr["epics"] = ["R-102"]
        pr["hygiene"]["since"] = isoformat(NOW - timedelta(days=15))
    pr = sample["prs"][key(815)]
    sample["prs"][key(823)].update(author="dev-a", draft=False, hygiene=deepcopy(pr["hygiene"]))
    rows = indexed(actions.prebatch(sample))
    assert not any(row.kind == "track" for row in rows.values())
    assert rows["stale:author:?"].refs == (key(801), key(814))
    assert rows["stale:author:?"].actors == ("lead-a",)
    assert dict(rows["hygiene:release:5.2"].facts)["busiest_author"] == "dev-a"
    pr["author"] = sample["prs"][key(823)]["author"] = None
    assert "busiest_author" not in dict(indexed(actions.prebatch(sample))["hygiene:release:5.2"].facts)


@pytest.mark.parametrize(("state", "missing", "expired", "with_p0", "expected"), [
    ("overdue", [], False, False, "off_track"),
    ("overdue", [], True, True, "unknown"),
    ("uncertain", [], False, False, "unknown"),
    ("upcoming", ["R-999"], False, False, "at_risk"),
    ("undated", [], False, False, "at_risk"),
    ("upcoming", [], False, True, "at_risk"),
    ("upcoming", [], False, False, "on_track"),
])
def test_verdict_precedence(sample, state, missing, expired, with_p0, expected):
    sample["gates"]["5.2/testing"].update(state=state, missing_epics=missing)
    if expired:
        sample["hygiene"]["oldest_at"] = isoformat(NOW - timedelta(hours=4))
        sample = graph.effective(sample, NOW)
    ranked = [Action("decide", "D-1", ("dev-a",), 0, 3, 0)] if with_p0 else []
    assert actions.verdict(sample, ranked).code == expected
    if expired:
        assert actions.verdict(sample, ranked).reasons == (("hygiene", "expired"),)


@pytest.mark.parametrize("source", ["roadmap", "decisions", "questions", "expectations", "github", "hygiene"])
def test_actions_respect_coverage(sample, source):
    sample["coverage"][source] = False
    assert all(graph.available(row.kind, sample["coverage"]) for row in actions.candidates(sample))


def test_rank_uniqueness_actors_and_attach_order(sample):
    rows = actions.rank(sample)
    assert len(indexed(rows)) == len(rows)
    for row in (*rows, *(m for row in rows for m in row.members)):
        assert bool(row.actors) == (row.kind != "hygiene")
        assert all(LOGIN.fullmatch(login) for login in row.actors)
        assert "storage" not in row.action_id
    assert actions.rank(sample, attach=lambda current: list(reversed(current))) == rows
    with pytest.raises(ValueError):
        actions.rank(sample, attach=lambda current: [*current, current[0]])


def test_action_days_consecutive_same_day_weekend_disappearance_and_return(monkeypatch, state):
    data = payloads(epics=[epic(111, holds=["D-1"])], decisions=[decision(1)])
    start = NOW + timedelta(days=3)
    for offset, supplied, expected in [
        (timedelta(), data, 1), (timedelta(hours=1), data, 1), (timedelta(days=1), data, 2),
        (timedelta(days=4), data, 3), (timedelta(days=5), payloads(), None), (timedelta(days=6), data, 1),
    ]:
        now = start + offset
        run_sync(monkeypatch, state, supplied, now)
        values = state.read_json(sync.SNAPSHOT)["graph"]["action_days"]
        assert values.get("decide:D-1") == expected
        assert state.read_json(f"graph-history/{now.date()}.json")["days"]["values"] == values
        assert "graph" not in state.read_json(f"history/{now.date()}.json")


@pytest.mark.parametrize("source", ["questions", "expectations", "unknown item"])
def test_action_days_keep_last_item_decision_during_incomplete_read(monkeypatch, state, source):
    data = payloads(epics=[epic(111, holds=["D-1"])], decisions=[decision(1)])
    incomplete = deepcopy(data)
    if source == "unknown item":
        incomplete["roadmap"]["categories"][0]["epics"][0]["epic"]["items"] = [item(123, "future-kind")]
    else:
        incomplete[source] = {}
    for index, input_data, count in [(0, data, 1), (1, incomplete, 1), (2, data, 2)]:
        now = NOW + timedelta(days=index)
        run_sync(monkeypatch, state, input_data, now)
        stored = state.read_json(sync.SNAPSHOT)["graph"]
        row = indexed(actions.prebatch(graph.effective(stored, now)))["decide:D-1"]
        assert row.cls == (2 if index == 1 else 1)
        assert stored["action_days"]["decide:D-1"] == count


def test_pr_days_pause_on_hygiene_failure(monkeypatch, state):
    data = payloads(epics=[epic(102, items=[item(801, "pullRequest")])])
    original = sync.graph_section

    def fresh_feed(config, prs, feed, snapshot, now):
        for endpoint in feed.endpoint_timestamps:
            feed.endpoint_timestamps[endpoint] = isoformat(now)
        feed.repo_data[REPO]["data_as_of"] = isoformat(now)
        return original(config, prs, feed, snapshot, now)

    monkeypatch.setattr(sync, "graph_section", fresh_feed)
    for offset, healthy, expected in [(0, True, 1), (1, False, 1), (2, True, 2), (3, True, 3)]:
        now = NOW + timedelta(days=offset)
        run_sync(monkeypatch, state, data, now, hygiene_ok=healthy)
        stored = state.read_json(sync.SNAPSHOT)["graph"]
        assert stored["action_days"][f"review:{key(801)}"] == expected
        rows = indexed(actions.prebatch(graph.effective(stored, now)))
        assert (f"review:{key(801)}" in rows) is healthy


def test_decision_days_pause_on_github_failure(monkeypatch, state):
    data = payloads(decisions=[decision(1, links=[link(801)])])
    original = OfflineGitHub.open_prs

    def unavailable(*args):
        raise IncompleteReadError("Synthetic unavailable repository")

    for offset, opener, expected in [(0, original, 1), (1, unavailable, 1), (2, original, 2)]:
        monkeypatch.setattr(OfflineGitHub, "open_prs", opener)
        now = NOW + timedelta(days=offset)
        run_sync(monkeypatch, state, data, now)
        stored = state.read_json(sync.SNAPSHOT)["graph"]
        assert stored["action_days"] == {"decide:D-1": expected}


def test_action_days_follow_members_when_batches_merge_and_split(monkeypatch, state):
    def data(*numbers):
        return payloads(epics=[epic(111, holds=[f"D-{n}" for n in numbers])],
                        decisions=[decision(n, level="high") for n in numbers])

    for offset, numbers, expected in [(0, (1, 2), (1, 1)), (1, (1, 2, 3), (2, 2, 1)),
                                      (2, (1, 2, 3), (3, 3, 2)), (3, (1, 3), (4, 3))]:
        now = NOW + timedelta(days=offset)
        run_sync(monkeypatch, state, data(*numbers), now)
        stored = state.read_json(sync.SNAPSHOT)["graph"]
        assert stored["action_days"] == {f"decide:D-{n}": count for n, count in zip(numbers, expected)}
        rows = [row for row in actions.rank(graph.effective(stored, now)) if row.kind == "decide"]
        assert len(rows) == (1 if len(numbers) == 3 else 2)
        assert [actions.action_day(row, stored["action_days"]) for row in rows] == [
            count if count >= 2 else None for count in ((min(expected),) if len(numbers) == 3 else expected)
        ]
