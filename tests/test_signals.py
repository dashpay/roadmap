from dataclasses import replace
from hashlib import sha256
from itertools import permutations
from random import Random

import pytest
from graph_fixture import (
    FOLDER,
    NOW,
    SLIPPING,
    STANDUP,
    key,
    meetings,
    report,
    shuffled_maps,
    signal_finding,
    signal_snapshot,
)
from test_graph import build

from dash_roadmap import actions, drift, signals

TODAY = "2026-12-21"
OLD = "2026-12-12"
OTHER = "standup-other"


@pytest.fixture
def graph(monkeypatch):
    return build(monkeypatch)


def load(state, graph, *findings):
    snapshot = signal_snapshot(graph)
    state.write_json("candidate.json", report(*findings))
    result = drift.run_drift(snapshot, state, folder=FOLDER, input_report="candidate.json", now=NOW)
    assert not result["rejected_findings"]
    return drift.load_signals(snapshot, state, FOLDER, None, graph)


def rank(graph, *items):
    attach = signals.attacher(graph, actions.prebatch(graph), items)
    return actions.rank(graph, attach=attach), attach


def test_golden_order_with_slipping_activation(state, graph):
    [signal] = load(state, graph, signal_finding(meetings(state)())).signals
    span = f"{STANDUP}:17:{17 + len(SLIPPING)}"
    expected = sha256(span.encode()).hexdigest()[:12]
    rows, _ = rank(graph, signal)
    assert rows[:7] + rows[8:] == actions.rank(graph)
    row = rows[7]
    assert (row.action_id, row.cls, row.leverage, row.severity, row.age_hours) == (
        f"follow-up:signal:{expected}", 1, 1, 1, None)
    assert row.inferred and row.actors == ("lead-a",) and row.refs == (key(805),)
    assert signal.wording("<#805>").sentence == "Confirm the status of <#805> — reported as slipping"
    rng = Random(857)
    for _ in range(200):
        assert rank(shuffled_maps(graph, rng), signal)[0] == rows


@pytest.mark.parametrize("node, quote, accepted", [
    (key(207), "Review #207", True), (key(207), "1207 item", False),
    (key(207), "x207a", False), (key(77), "77", False),
    (key(901), "901 done", True), (key(810), "STORAGES", True),
    (key(801), "sample samples", False), (key(801), "Samples changed", False),
    (key(801), "Samples changes", True), ("D-7", "7 comments", False),
    ("D-7", "D-7", True), ("D-7", "D 7", True), ("D-7", "Decision 7", True),
    ("D-7", "D-70", False), ("D-7", "Choose options", True),
    ("R-101", "epic 101", True), ("R-101", "R-101", True),
    ("gate:5.2/testing", "testing", True), ("R-102", "milestones", True),
])
def test_anchors(graph, node, quote, accepted):
    for n in (207, 77):
        graph["prs"][key(n)] = graph["prs"][key(801)] | {"number": n}
    graph["prs"][key(810)]["hygiene"]["asks"][0]["area"] = "wallet-storage"
    assert signals.anchors(graph, node, quote) is accepted


def test_stopwords_and_minimum_length(graph):
    words = ("about after before dashpay feature platform protocol quantum release should state support "
             "token update version wallet which would contract decision identity network tiny").split()
    graph["epics"]["R-101"]["title"] = " ".join(words)
    assert not signals.anchors(graph, "R-101", " ".join(w + "s" for w in words))


def test_meeting_date_and_cursor_order():
    entry = {"modified_time": "2026-12-22T00:01:00+02:00"}
    assert signals.meeting_date(entry) == TODAY
    assert signals.meeting_date(entry | {"name": "2026/12/17 and 2026-12-18"}) == "2026-12-17"
    files = {"a": entry, "b": entry, "z": entry | {"name": "2026-12-22"}}
    assert signals.newest_meeting(files, TODAY) == "b"
    files["a"] = {"modified_time": "2026-12-21T23:59:00Z"}
    assert signals.newest_meeting(files, TODAY) == "a"
    assert signals.newest_meeting(files, OLD) is None


@pytest.mark.parametrize("content, first, second, day, extra, cls, actor", [
    ("**DEV-B:** 805 stuck\n**dev-c:** Agreed", "805 stuck", "Agreed", TODAY, False, 0, "dev-b"),
    ("**DEV-B:** 805 stuck\n**dev-c:** Agreed", "805 stuck", "Agreed", "2026-12-14", False, 0, "dev-b"),
    ("**Someone:** 805 stuck\nAgreed", "805 stuck", "Agreed", TODAY, False, 1, "lead-a"),
    ("**DEV-B:** 805 stuck\n**dev-c:** Agreed", "805 stuck\n**dev-c:** Agreed", "Agreed", TODAY, False, 1, "lead-a"),
    ("**dev-b:** 805 stuck\n805 stuck\n**dev-c:** Agreed", "805 stuck", "Agreed", TODAY, False, 1, "lead-a"),
    ("805 stuck\nAgreed", "805 stuck", "Agreed", TODAY, False, 1, "lead-a"),
    ("**DEV-B:** 805 stuck\n**dev-c:** Agreed", "805 stuck", "Agreed", TODAY, True, 1, "dev-b"),
    ("**DEV-B:** 805 stuck\n**dev-c:** Agreed", "805 stuck", "Agreed", "2026-12-22", False, None, None),
    ("**DEV-B:** 805 stuck\n**dev-c:** Agreed", "805 stuck", "Agreed", OLD, False, None, None),
    ("**DEV-B:** stuck\n**dev-c:** Agreed", "stuck", "Agreed", TODAY, False, 2, "lead-a"),
])
def test_witness_matrix(state, graph, content, first, second, day, extra, cls, actor):
    entries = [(STANDUP, day, content)]
    if extra:
        entries.append(("standup-z", TODAY, "Another meeting"))
    cite = meetings(state, *entries)
    [signal] = load(state, graph, signal_finding(cite(first, "dev-b"), cite(second, "dev-c"),
                                                classification="blocked", topic="Schedule")).signals
    rows, _ = rank(graph, signal)
    assert (signal.witness is not None) == (cls == 0)
    assert [(row.cls, row.actors[0]) for row in rows if row.inferred] == ([] if cls is None else [(cls, actor)])
    if cls == 0:
        assert signal.witness[1].speaker == "DEV-B"
        assert signal.witness[1].speaker_key == "dev-b"
    if cls == 2:
        assert rows[-1].trailing and rows[-1].leverage == 0


def test_future_citation_preserves_current_witness(state, graph):
    cite = meetings(state, (STANDUP, TODAY, "**dev-b:** 805 stuck\n**dev-c:** Agreed"),
                    (OTHER, "2026-12-22", "**dev-i:** Later update"))
    finding = signal_finding(cite("Later update", "dev-i", OTHER), cite("805 stuck", "dev-b"),
                             cite("Agreed", "dev-c"), classification="blocked")
    [signal] = load(state, graph, finding).signals
    assert signal.current and signal.meeting_order[0] == TODAY
    node, first, second = signal.witness
    assert node == key(805) and first.file_id == second.file_id == STANDUP
    assert (first.speaker_key, second.speaker_key) == ("dev-b", "dev-c")
    [row] = [r for r in rank(graph, signal)[0] if r.inferred]
    assert row.cls == 0 and row.signals == (signal.id,)


def test_same_label_and_old_anchor_cannot_promote(state, graph):
    cite = meetings(state, (STANDUP, TODAY, "**Dev Example:** 805 stuck\n**dev  example:** Agreed"))
    [signal] = load(state, graph, signal_finding(cite("805 stuck"), cite("Agreed"), classification="blocked")).signals
    assert not signal.witness and all(c.speaker_key == "dev example" for c in signal.facts)
    cite = meetings(state, (OTHER, OLD, "**dev-i:** 805 stuck"),
                    (STANDUP, TODAY, "**DEV-B:** Waiting\n**dev-c:** Agreed"))
    [signal] = load(state, graph, signal_finding(cite("805 stuck", "dev-i", OTHER), cite("Waiting", "dev-b"),
                                                cite("Agreed", "dev-c"), classification="blocked")).signals
    assert not signal.witness
    assert [r.cls for r in rank(graph, signal)[0] if r.inferred] == [2]


def test_witness_selects_subject_proof_order_and_actor(state, graph):
    cite = meetings(state, (OTHER, OLD, "**dev-i:** 805 stuck"),
                    (STANDUP, TODAY, "**Dev Example:** 802 blocked\n**DEV-C:** Waiting"),
                    ("standup-future", "2026-12-22", "Later"))
    [signal] = load(state, graph, signal_finding(cite("805 stuck", "dev-i", OTHER), cite("Waiting", "dev-c"),
                                                cite("802 blocked"), about=[key(805), key(802)],
                                                classification="blocked")).signals
    a, c1, c2 = signal.witness
    assert a == signal.label == key(802)
    assert signal.proofs[:2] == (c1, c2) and c1.quote == "802 blocked" and c2.quote == "Waiting"
    [row] = [r for r in rank(graph, signal)[0] if r.inferred]
    assert row.cls == 0 and row.actors == ("dev-c",) and row.refs == (a,)


def test_witness_prefers_shared_anchor_then_about_position_then_spans(state, graph):
    text = "**dev-i:** 805 first\n**dev-b:** 802 early\n**dev-c:** 802 late\n**dev-g:** 802 last"
    cite = meetings(state, (STANDUP, TODAY, text))
    quotes = [cite("802 last", "dev-g"), cite("802 late", "dev-c"), cite("805 first", "dev-i"),
              cite("802 early", "dev-b")]
    [signal] = load(state, graph, signal_finding(*quotes, about=[key(805), key(802)], classification="blocked")).signals
    assert signal.label == key(802)
    assert [c.quote for c in signal.proofs[:2]] == ["802 early", "802 late"]


@pytest.mark.parametrize("speaker, cited", [("dev", "dev"), ("dev-b", "DEV-C"), ("Dev Example", "Dev Example")])
def test_actor_only_from_verified_label_anchor(state, graph, speaker, cited):
    cite = meetings(state, (STANDUP, TODAY, f"**{speaker}:** 805 stuck\n**dev-c:** 802 delayed"))
    [signal] = load(state, graph, signal_finding(cite("805 stuck", cited), cite("802 delayed", "dev-c"),
                                                about=[key(805), key(802)])).signals
    [row] = [r for r in rank(graph, signal)[0] if r.inferred]
    assert row.actors == ("lead-a",)


@pytest.mark.parametrize("word", ["done", "finished", "completed", "merged", "landed", "shipped"])
def test_done_window(word):
    assert signals.done_word("We " + word)
    assert not signals.done_word(f"805 isn\u2019t {word} yet")
    for negation in "not never almost nearly until once when if before wasn't".split():
        assert not signals.done_word(negation.ljust(40) + word)
        assert signals.done_word(negation.ljust(41) + word)
    assert not signals.done_word(word + "more")


def test_negated_merge_creates_no_open_work_note(state, graph):
    quote = "805 isn\u2019t merged yet"
    cite = meetings(state, (STANDUP, TODAY, quote))
    [signal] = load(state, graph, signal_finding(cite(quote), classification="on_plan")).signals
    assert signal.anchored == (key(805),)
    assert not rank(graph, signal)[1].notes


def test_notes_unmapped_and_no_claim_across_quotes(state, graph):
    quotes = ["R-101 done", "R-102 not done", "802 remains", "finished", "Scope changed",
              "No reference", "R-103 completed", "805 shipped"]
    cite = meetings(state, (STANDUP, TODAY, "\n".join(quotes)), (OTHER, OLD, "R-101 slipped\n805 late"))
    findings = [
        signal_finding(cite(quotes[0]), about=["R-101"], classification="on_plan"),
        signal_finding(cite(quotes[1]), about=["R-102"], classification="on_plan"),
        signal_finding(cite(quotes[2]), cite(quotes[3]), about=[key(802)], classification="on_plan"),
        signal_finding(cite(quotes[4]), classification="scope_shift"),
        signal_finding(cite(quotes[5])),
        signal_finding(cite(quotes[6]), about=["R-103"], classification="on_plan"),
        signal_finding(cite(quotes[7]), classification="on_plan"),
        signal_finding(cite("R-101 slipped", identifier=OTHER), about=["R-101"]),
        signal_finding(cite("805 late", identifier=OTHER)),
    ]
    rows, attach = rank(graph, *load(state, graph, *findings).signals)
    assert rows == actions.rank(graph) and attach.unmapped == 1
    assert sorted((n.kind, n.node) for n in attach.notes) == [
        ("Said done, still open", "R-101"), ("Said done, still open", key(805)),
        ("Scope", None), ("epic", "R-101")]
    note = next(n for n in attach.notes if n.node == "R-101" and n.kind != "epic")
    assert note.counts["issues"] == 1 and note.counts["decisions"] == 5


def test_structured_rows_invariant_and_track_not_batched(state, graph):
    for n in (810, 811, 812):
        graph["prs"][key(n)]["author"] = "dev-z"
    baseline = actions.rank(graph)
    assert len([r for r in baseline if r.kind == "track"]) == 2
    cite = meetings(state, (STANDUP, TODAY, "820 drift\n814 drift\nD-1 delayed\n801 late\n801 stuck\n805 late"))
    items = load(state, graph,
                 signal_finding(cite("820 drift"), classification="off_plan", about=[key(820)]),
                 signal_finding(cite("814 drift"), classification="off_plan", about=[key(814)]),
                 signal_finding(cite("D-1 delayed"), about=["D-1"]),
                 signal_finding(cite("801 late"), about=[key(801)], reason="review waiting"),
                 signal_finding(cite("801 stuck"), about=[key(801)], reason="blocked now", classification="blocked"),
                 signal_finding(cite("805 late"), supports=opaque("decide:D-12"))).signals
    rows, _ = rank(graph, *items)
    assert [replace(r, reason=None, signals=()) for r in rows if not r.inferred] == baseline
    assert rows == rank(graph, *reversed(items))[0]
    [new] = [r for r in rows if r.inferred]
    assert new.kind == "track" and new.cls == new.leverage == 1 and new.refs == (key(814),)
    assert {r.target for r in rows if r.signals and not r.inferred} == {
        "D-12", key(801), "author:dev-f", "batch:decider-e:P2:R-101"}
    review = next(r for r in rows if r.target == key(801))
    assert len(review.signals) == 2 and review.reason == "blocked now"


def opaque(identifier):
    return "A-" + sha256(identifier.encode()).hexdigest()[:10]


@pytest.mark.parametrize("about, quote, target, valid", [
    (["D-1"], "D-1 slipped", "decide:D-1", True),
    (["R-101"], "R-101 slipped", "decide:D-1", True),
    (["D-1"], "D-1 slipped", "decide:D-2", False),
    (["D-1", "D-12"], "D-1 slipped", "decide:D-12", False),
    ([key(805)], "805 slipped", "decide:D-12", True),
])
def test_support_requires_anchor_within_one_edge(state, graph, about, quote, target, valid):
    cite = meetings(state, (STANDUP, TODAY, quote))
    [signal] = load(state, graph, signal_finding(cite(quote), about=about, supports=opaque(target))).signals
    assert ("supports" in signal.finding) == valid
    assert signal.finding.get("link_lost", False) == (not valid)


def test_distinct_spans_coalesce_in_any_order(state, graph):
    cite = meetings(state, (STANDUP, TODAY, "805 stuck\n802 delayed"))
    a, b = cite("805 stuck"), cite("802 delayed")
    both = [key(805), key(802)]
    cases = [signal_finding(a, b, about=both), signal_finding(a, b, classification="blocked"),
             signal_finding(b, a, a, classification="blocked", about=both, summary="Zed"),
             signal_finding(b, a, a, classification="blocked", about=both, summary="Alpha")]
    for findings in permutations(cases):
        result = load(state, graph, *findings)
        assert result.merged == 3
        [signal] = result.signals
        assert signal.finding["summary"] == "Alpha"
        assert signal.id == sha256(f"{STANDUP}:0:9\n{STANDUP}:10:21".encode()).hexdigest()[:12]


@pytest.mark.parametrize("action, topic", [
    ("Merge this PR", "Schedule"), ("mE\u200brGe #8\u200b05", "Schedule"),
    ("Check 805", "Schedule"), ("Check progress", "PR"), ("Check progress", "Plan 805"),
    ("Check progress", "approve"), ("Check PRs", "Schedule"), ("Landing soon", "Schedule"),
])
def test_topic_only_fixed_wording(state, graph, action, topic):
    finding = signal_finding(meetings(state)(), recommended_action=action, topic=topic, classification="blocked")
    finding.pop("about")
    [signal] = load(state, graph, finding).signals
    assert signal.wording().sentence == "Discuss a point reported as blocked — not linked to an item"
    assert signal.wording().topic is None


def test_recheck_after_clipping_and_reload(state, graph):
    cite = meetings(state, (STANDUP, TODAY, "R-101 is late"))
    finding = signal_finding(cite("R-101 is late"), about=["R-101"], recommended_action="Mergeable later",
                             reason="Merger delayed", summary="Mergeable again")
    [signal] = load(state, graph, finding).signals
    assert signal.wording().sentence == "Mergeable later"
    assert signal.wording(limit=5).sentence.startswith("Confirm the status of R-101")
    graph["coverage"]["decisions"] = False
    [signal] = drift.load_signals(signal_snapshot(graph), state, FOLDER, None, graph).signals
    assert signal.wording().sentence.startswith("Confirm the status of R-101")
    assert signal.explanation("reason", 5) is None
    assert signal.explanation("summary", 5) == "mentioned in the standup"


@pytest.mark.parametrize("action, topic", [
    ("Merge #805", "Activation"), ("Merge #8\u200b05", "Activation"), ("Check timing", "Activation 805"),
])
def test_blocked_pr_named_only_by_number_filters_advice(state, graph, action, topic):
    assert graph["prs"][key(805)]["blocked_by"] == ["D-12"]
    cite = meetings(state, (STANDUP, TODAY, "R-111 slipped"))
    finding = signal_finding(cite("R-111 slipped"), about=["R-111"], recommended_action=action, topic=topic,
                             reason="merging it unblocks the gate", summary="Merge it today")
    [signal] = load(state, graph, finding).signals
    assert signal.explanation("reason") is None
    assert signal.explanation("summary") == "mentioned in the standup"


@pytest.mark.parametrize("reason", ["see https:\u200b//example.invalid", "see www\u200b.example.invalid"])
def test_hidden_link_drops_only_reason(state, graph, reason):
    [signal] = load(state, graph, signal_finding(meetings(state)(), reason=reason)).signals
    stored = state.read_json(drift.REPORT)
    assert stored["annotations_dropped"] == 1
    assert "reason" not in stored["findings"][0] and "reason" not in signal.finding


def test_blocked_pr_and_lost_support_filter_hidden_advice(state, graph):
    cite = meetings(state, (STANDUP, TODAY, "805 blocked\n801 blocked"))
    hidden = "mE\u200brGe #8\u200b05"
    fields = dict(recommended_action=hidden, reason=hidden, summary=hidden)
    [signal] = load(state, graph, signal_finding(cite("805 blocked"), **fields)).signals
    assert signal.wording().sentence.startswith("Confirm the status of")
    assert signal.explanation("reason") is None
    assert signal.explanation("summary") == "mentioned in the standup"
    [signal] = load(state, graph, signal_finding(cite("801 blocked"), about=[key(801)],
                                                supports=opaque(f"review:{key(801)}"), **fields)).signals
    assert "supports" in signal.finding
    graph["coverage"]["hygiene"] = False
    [signal] = drift.load_signals(signal_snapshot(graph), state, FOLDER, None, graph).signals
    assert signal.finding["link_lost"] and "supports" not in signal.finding
    assert signal.wording().sentence.startswith("Confirm the status of")
    assert signal.explanation("reason") is None


@pytest.mark.parametrize("explicit", [False, True])
def test_unranked_decision_cannot_swallow_epic_witness(state, graph, explicit):
    cite = meetings(state, (STANDUP, TODAY, "**dev-b:** R-111 blocked by D-15\n**dev-c:** Agreed"))
    finding = signal_finding(cite("R-111 blocked by D-15", "dev-b"), cite("Agreed", "dev-c"),
                             about=["D-15", "R-111"], classification="blocked")
    if explicit:
        finding["supports"] = opaque("decide:D-15")
    [signal] = load(state, graph, finding).signals
    assert ("supports" in signal.finding) == explicit
    assert signal.anchored == ("D-15", "R-111") and signal.witness[0] == "R-111"
    [row] = [r for r in rank(graph, signal)[0] if signal.id in r.signals]
    assert row.kind == "follow-up" and row.cls == 0 and row.refs == ("R-111",)


def test_support_counts_only_the_target_or_a_named_pr(state, graph):
    cite = meetings(state, (STANDUP, TODAY, "D-1 slipped\n820 drifting"))
    # The gate names affected epics, but a decision on one of those epics is two hops away.
    gate = signal_finding(cite("D-1 slipped"), about=["D-1"], supports=opaque("re-date:gate:5.2/testing"))
    for n in (810, 811, 812, 813, 814):
        graph["prs"][key(n)]["author"] = "dev-f"
    track = signal_finding(cite("820 drifting"), about=[key(820)], supports=opaque("track:author:dev-f"))
    items = load(state, graph, gate, track).signals
    by_node = {s.label: s.finding for s in items}
    assert "supports" not in by_node["D-1"]
    assert by_node[key(820)]["supports"] == track["supports"]


def test_split_meeting_and_qualifying_anchor_below_p0(state, graph):
    cite = meetings(state, (OTHER, OLD, "**dev-i:** 805 stuck"),
                    (STANDUP, TODAY, "**dev-c:** 802 delayed"), ("standup-z", TODAY, "**dev-b:** 802 waiting"))
    [signal] = load(state, graph, signal_finding(cite("805 stuck", "dev-i", OTHER),
                                                cite("802 delayed", "dev-c"), cite("802 waiting", "dev-b", "standup-z"),
                                                classification="blocked", about=[key(805), key(802)])).signals
    assert signal.witness is None and signal.label == key(802)
    [row] = [r for r in rank(graph, signal)[0] if r.inferred]
    assert row.cls == 1 and row.actors == ("dev-c",)


def test_snapshot_pr_and_lost_link_each_disable_otherwise_safe_text(state, graph):
    cite = meetings(state, (STANDUP, TODAY, "R-101 late"))
    snapshot = {"type": "snapshot", "pr_key": key(801), "stage": "ready-for-human", "age_hours": 42}
    finding = signal_finding(cite("R-101 late"), about=["R-101"])
    for candidate in (finding | {"citations": [cite("R-101 late"), snapshot]},
                      finding | {"about": ["R-101", "D-999"]}, finding | {"supports": "A-0000000000"}):
        [signal] = load(state, graph, candidate).signals
        assert signal.wording().sentence == "Confirm the status of R-101 — reported as slipping"


def test_unavailable_advice_and_hidden_control_characters(state, graph):
    cite = meetings(state, (STANDUP, TODAY, "R-101 late"))
    for text in ("mE\u200brGe #8\u200b05", "Me\0rge", "Look at 8\u200b05", "A" * 154 + " Mergeable"):
        finding = signal_finding(cite("R-101 late"), about=["R-101"], recommended_action=text)
        [signal] = load(state, graph, finding).signals
        assert signal.wording().sentence.startswith("Confirm the status of")
    graph["coverage"]["decisions"] = False
    [signal] = load(state, graph, signal_finding(cite("R-101 late"), about=["R-101"],
                                                recommended_action="Merge this PR")).signals
    assert signal.wording().sentence.startswith("Confirm the status of")
