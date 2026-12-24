import json
import re
from dataclasses import replace
from datetime import timedelta

import pytest
from graph_fixture import (
    FOLDER,
    NOW,
    STAMP,
    config,
    key,
    meetings,
    signal_finding,
    signal_snapshot,
)
from test_graph import build
from test_signals import load

from dash_roadmap import actions, card, cli, digest, drift, signals
from dash_roadmap import graph as release_graph
from dash_roadmap.slack_blocks import MESSAGE_OPTIONS, validate_message

LINK = re.compile(r"<([^<>]+)\|([^<>]+)>")


@pytest.fixture
def graph(monkeypatch):
    return build(monkeypatch)


def render(graph, **kwargs):
    return card.build_card(graph, config(), NOW, **kwargs)


def text(block):
    return block["text"]["text"]


def container(parent, title):
    return next(b for b in parent["blocks"] if b["type"] == "container" and b["title"]["text"].startswith(title))


def cells(parent):
    table = next(b for b in parent["blocks"] if b["type"] == "table")
    return [[c["text"] for c in row] for row in table["rows"]]


def all_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(map(all_text, value))
    if isinstance(value, dict):
        return "\n".join(map(all_text, value.values()))
    return ""


def test_world_card(graph, state):
    citation = meetings(state)()
    signal_set = load(state, graph, signal_finding(citation))
    files = drift.active_transcripts(state, "platform", FOLDER)
    graph["action_days"] = {a.action_id: 3 for a in actions.prebatch(graph)}
    parent, replies, urls = render(graph, signal_set=signal_set, active_files=files)
    assert [b["type"] for b in parent["blocks"]] == [
        "section", "section", "table", "container", "container", "container", "context", "context"]
    assert text(parent["blocks"][0]) == (
        "*Sample team · 5.2 · Dec 21*\n🔴 *Off track* · Testing gate is 6 days past Dec 15"
        " · Release gate is Jan 15, 25 days left\n12 open items in 11 epics · 12 decisions and 1 late review in the way"
    )
    first = text(parent["blocks"][1]).splitlines()[1:]
    assert [len(LINK.findall(s)) for s in first] == [0, 1, 2, 1, 2]
    assert all(s.endswith("day 3") and len(s) <= 560 for s in first)
    more = container(parent, "7 more actions")
    assert len(more["child_blocks"]) == 7
    assert "day 3" not in all_text(more)
    assert "Confirm the status of" in text(more["child_blocks"][2])
    assert "Beyond the 5.2 gates · 1 epic" in all_text(parent)
    assert len(cells(parent)) == 10
    assert validate_message(parent, parent=True)[0] == 25
    assert len(replies) == 1 and validate_message(replies[0])[0] == 2
    assert "*8 · Sample change 805*" in all_text(replies)
    assert "1 verified quote in thread" in all_text(parent)
    assert all(payload.items() >= MESSAGE_OPTIONS.items() for payload in [parent, *replies])
    assert set(url for url, _ in LINK.findall(all_text([parent, *replies]))) <= urls


def test_stress_rows_and_overflow(graph, monkeypatch):
    long = "&" * 300
    template = graph["epics"]["R-101"]
    for i in range(201, 233):
        identifier = f"R-{i}"
        graph["epics"][identifier] = template | {"id": identifier, "title": long, "anchor": None,
                                                "open": {n: [] for n in template["open"]}}
    graph["decisions"].update({
        f"D-{9_000_000_000+i}": graph["decisions"]["D-1"] | {"question": long} for i in range(60)})
    rows = [actions.Action("decide", f"D-{9_000_000_000+i}", ("a"*39, "b"*39, "c"*39, "d"*39),
                           2, 1, 1) for i in range(60)]
    monkeypatch.setattr(actions, "rank", lambda *a, **kw: rows)
    parent, replies, _ = render(graph)
    for payload in [parent, *replies]:
        blocks, chars = validate_message(payload, parent=payload is parent)
        assert blocks <= 50 and chars <= 40_000
    for line in text(parent["blocks"][1]).splitlines()[1:]:
        assert len(line) <= 560 and len(LINK.findall(line)) <= 3
    for identifier in (r.target for r in rows):
        assert all_text([parent, *replies]).count(f"|{identifier}>") == 1
    for i in range(201, 233):
        assert all_text([parent, *replies]).count(f"|R-{i}>") == 1


def test_proof_witness_coordinates_and_deduplication(graph, monkeypatch):
    facts = tuple(signals.CitationFact("file-example", str(i)*64, i*200, i*200+160,
                                      chr(65+i)+"&"*159, "2026-12-21", None, None,
                                      frozenset({key(805)}), False) for i in range(1, 4))
    finding = signal_finding(*({"type": "transcript", "transcript_file_id": c.file_id,
                                "start_char": c.start, "end_char": c.end, "speaker": "&"*120}
                               for c in facts), classification="blocked")
    signal = signals.Signal("example", finding, facts, ("2026-12-21", NOW, "file-example"),
                            (key(805),), True, key(805), (key(805), facts[2], facts[1]), False, True)
    follow = actions.Action("follow-up", "signal:example", ("dev-b",), 0, 1, 1,
                            refs=(key(805),), signals=("example",))
    graph["prs"][key(805)]["title"] = "&"*601
    filler = actions.Action("re-date", "gate:5.2/testing", ("lead-a",), 0, 1, 1)
    monkeypatch.setattr(actions, "rank", lambda *a, **kw: [follow] + [filler]*14 + [follow])
    notes = [signals.Note("epic", signal, "R-101", {})]*2 + [signals.Note("Scope", signal, None, {})]*3
    monkeypatch.setattr(signals, "attacher", lambda *a: type("Attachment", (), {"notes": notes, "unmapped": 0})())
    parent, replies, _ = render(graph, signal_set=drift.SignalSet((signal,), 0, 0, 0, ()))
    proof = [b["elements"] for r in replies for b in r["blocks"] if b["type"] == "context"]
    assert len(proof) == 7
    assert [e["text"][-11:-1] for e in proof[0][1:]] == ["3"*10, "2"*10, "1"*10]
    assert "Dec 21 standup" in proof[0][1]["text"] and not LINK.search(proof[0][1]["text"])
    assert "(unconfirmed)" in proof[0][1]["text"]
    for entry in proof:
        assert len(entry[0]["text"]) <= 440
        assert all(len(piece["text"]) <= 1460 for piece in entry[1:])
    for coordinate in ("16 ·", "Epic note 1 ·", "Epic note 2 ·", "Change 1 ·", "Change 2 ·", "Change 3 ·"):
        assert any(coordinate in entry[0]["text"] for entry in proof)
    assert all("same as action 1, quote 1" in entry[1]["text"] for entry in proof[1:])
    assert "3 verified quotes in thread" in all_text(parent)


def test_owners_track_targets_members_and_table_holds(graph, monkeypatch):
    review = actions.Action("review", key(801), ("dev-b",), 0, 1, 1, epic="R-102")
    group = actions.Action("unblock-review", "area:example", ("lead-a",), 1, 1, 2,
                           refs=(key(801), key(810)), facts=(("area", "storage"), ("approver", "rev-d")))
    decisions = [actions.Action("decide", k, ("dev-b",), 0, 1, 1, refs=(key(805),),
                               facts=(("frees_prs", 1),)) for k in ("D-12", "D-13")]
    graph["decisions"]["D-13"]["question"] = "Text mentions D-7"
    rows = [review, group, replace(group, target="area:other"), *decisions]
    monkeypatch.setattr(actions, "rank", lambda *a, **kw: rows)
    graph["epics"]["R-106"]["open"]["decisions"] = []
    graph["epics"]["R-106"]["open"]["questions"] = ["Q-21"]
    graph["epics"]["R-107"]["open"]["decisions"] = []
    graph["epics"]["R-107"]["open"]["expectations"] = ["E-31"]
    graph["epics"]["R-108"]["open"]["decisions"] = []
    graph["epics"]["R-108"]["hidden_holds"] = 1
    parent, _, _ = render(graph)
    display = text(parent["blocks"][1])
    assert [label for _, label in LINK.findall(display)].count("#801") == 1
    assert [label for _, label in LINK.findall(display)].count("#810") == 1
    assert [label for _, label in LINK.findall(display)].count("#805") == 1
    assert "frees 1 PR" in display and "Text mentions D-7" in display
    held = {row[0].split()[-1]: row[-1] for row in cells(parent)[1:] if row[0].startswith("Example milestone")}
    assert "action 1" in held["102"] and "D-3" in held["102"] and "D-3" not in held["101"]
    assert "3 more holds" in held["101"]
    assert "Q-21" in held["106"] and "E-31" in held["107"] and "1 hold not visible" in held["108"]
    with pytest.raises(ValueError, match="Unplanned"):
        card.OwnerPlan().reference(("prs", key(801)), 1)


def test_long_link_compaction_and_link_budget(graph, monkeypatch):
    repo = "example-org/" + "x"*3000
    number = 9_999_999_999_999_999_999
    identity = repo + f"#{number}"
    graph["prs"][identity] = graph["prs"][key(801)] | {"repo": repo, "number": number, "title": "&"*300}
    refs = (identity, *tuple(graph["prs"])[:12])
    opener = actions.Action("review", identity, ("a"*39,)*3, 0, 3, 1)
    group = actions.Action("stale", "author:example", ("b"*39,), 1, 2, 1, refs=refs)
    monkeypatch.setattr(actions, "rank", lambda *a, **kw: [opener, group])
    parent, _, _ = render(graph)
    first = text(parent["blocks"][1]).splitlines()
    assert f"PR #{number}" in first[1] and repo not in first[1]
    assert "13 PRs" in first[2] and "+10 more" in first[2]
    assert all(len(s) <= 560 and len(LINK.findall(s)) <= 3 for s in first)
    assert validate_message(parent, parent=True)


@pytest.mark.parametrize("columns", [3, 4])
def test_table_variants(graph, monkeypatch, columns):
    monkeypatch.setattr(card, "TABLE_COLUMNS", columns)
    node = graph["epics"]["R-101"]
    node.update(status="unverified", hidden_holds=1)
    parent, _, _ = render(graph)
    table = cells(parent)
    assert all(len(row) == columns for row in table)
    assert ("Testing" in table[1][0]) is (columns == 3)
    assert table[1][-2] == "—" and "1 hold not visible · not fully read" in table[1][-1]
    assert table[-1][0] == "3 epics with nothing open"
    for epic in graph["epics"].values():
        epic.update(status="closed", committed=False)
    for gate in graph["gates"].values():
        gate.update(state="closed", missing_epics=[])
    assert cells(render(graph)[0])[1][0] == "All 5.2 epics are closed"
    graph["gates"]["5.2/testing"].update(state="missing", missing_epics=["R-101"])
    assert cells(render(graph)[0])[1][0] == "1 configured epic is not in the register"
    for gate in graph["gates"].values():
        gate.update(state="no_scope", missing_epics=[])
    assert cells(render(graph)[0])[1][0] == "No epics are assigned to the 5.2 gates"
    unread = release_graph.unread_projection(graph, "unavailable")
    for stamp, expected in [(STAMP, "Roadmap unavailable since Dec 21, 09:00 UTC"),
                            (None, "Roadmap has not been read yet")]:
        unread["register"]["last_ok_at"] = stamp
        assert cells(render(unread)[0])[1][0] == expected


@pytest.mark.parametrize("missing,code,expected", [
    (("hygiene",), "expired", "PR Hygiene data is 4 h old, limit 3 h"),
    (("decisions",), "register_unavailable", "Decisions Register could not be read"),
    (("roadmap", "decisions", "questions", "expectations"), "register_unconfigured", "Decisions Register is not connected"),
    (("github",), None, "GitHub data is incomplete"),
    (("expectations",), "register_unavailable", "expectations could not be read"),
    (("questions",), "register_unavailable", "questions could not be read"),
    (("decisions", "hygiene"), "expired", "until all sources are back"),
    (("roadmap", "decisions", "hygiene"), "register_disabled", "Decisions Register is not connected"),
])
def test_degraded_sources(graph, missing, code, expected):
    for name in missing:
        graph["coverage"][name] = False
        if name in graph["register"]["errors"]:
            graph["register"]["errors"][name] = code
    if "hygiene" in missing:
        graph["hygiene"].update(code="expired", oldest_at="2026-12-21T05:00:00Z")
    parent, replies, _ = render(graph)
    assert expected in all_text(parent)
    if not release_graph.available("review", graph["coverage"]):
        assert "waiting 42 h" not in all_text([parent, *replies])
    assert validate_message(parent, parent=True)


def test_review_age_is_waiting_not_how_late(graph):
    parent, replies, _ = render(graph)
    assert "waiting 42 h, late" in all_text(parent)
    assert not re.search(r"\b\d+ h late", all_text([parent, *replies]))


def test_disclosure_trim_order_and_table_pointer(graph, monkeypatch):
    template = graph["epics"]["R-101"]
    for i in range(201, 210):
        identifier = f"R-{i}"
        graph["epics"][identifier] = template | {"id": identifier, "anchor": None}
    graph["delta"].update(baseline_at=STAMP, opened=["D-1"])
    validate = validate_message
    removed = []

    def small(payload, *, parent=False):
        if parent:
            titles = [b["title"]["text"] for b in payload["blocks"] if b["type"] == "container"]
            removed.append(titles)
            if len(titles) > 1:
                raise card.InvalidBlocks("Artificial limit")
        return validate(payload, parent=parent)

    monkeypatch.setattr(card, "validate_message", small)
    parent, replies, _ = render(graph)
    assert [len(titles) for titles in removed[:4]] == [4, 3, 2, 1]
    assert all(t.startswith("Beyond") for t in set(removed[0])-set(removed[1]))
    assert all(t.startswith("What changed") for t in set(removed[1])-set(removed[2]))
    assert all(t.startswith("Where") for t in set(removed[2])-set(removed[3]))
    assert cells(parent)[-2][-1] == "See thread"
    assert len(parent["blocks"]) == 6
    assert "*More*" in all_text(replies)


def test_text_normalization_guard_and_bounded_retry(graph):
    assert card.safe_text("a\tb\r\nc\x00d\u200be\u00adf\ud800g", "plain") == "a b cdefg"
    for target in ("slack", "plain"):
        assert card.safe_text("example.\u200bus example.\u00adus пример.рф", target) == "example․us example․us пример․рф"
        assert card.safe_text("example.usage", target, 10) == "example․us…"
    assert digest.Row((card.SafeProse("example.usage tail"),)).bounded("slack", 11, len) == "example․us…"
    hostile = "<!channel> <@U123> <HtTpS://example.us|click> example.\u200bus " + chr(96) + "x" + chr(96)
    graph["decisions"]["D-13"]["question"] = hostile
    graph["epics"]["R-101"]["title"] = hostile
    graph["prs"][key(801)]["title"] = hostile
    parent, replies, urls = render(graph)
    combined = all_text([parent, *replies]) + card.render_card_html(parent, replies, urls)
    assert "example.us" not in combined and "<!channel>" not in combined and "<@U123>" not in combined
    assert "example․us" in combined


def test_preview_tokens_and_csp(graph):
    parent, replies, urls = render(graph)
    parent["blocks"][1]["text"]["text"] += '\n<https://example.us/"|hostile> &lt;script&gt; &amp;lt;'
    preview = card.render_card_html(parent, replies, urls)
    assert "Content-Security-Policy" in preview and "default-src" in preview
    assert '<a href="https://example.us' not in preview and "<script>" not in preview
    assert "&lt;script&gt; &amp;lt;" in preview
    assert "<details>" in preview and "<details open" not in preview and "<pre>" in preview
    assert "approximation of Slack" in preview


def test_register_links(monkeypatch):
    origin = "https://register.example-org.test"
    monkeypatch.setenv("DASH_ROADMAP_DECISIONS_TRUSTED_ORIGIN", origin)
    for prefix in "RDQE":
        identifier = f"{prefix}-7"
        link = digest.register_link(origin, identifier)
        assert link.url == f"{origin}/#/{prefix.lower()}/{identifier}" and link.render("plain") == identifier
    for identifier in ("A-7", "D-0", "D-01", "D-1/extra", "D-1\n"):
        assert digest.register_link(origin, identifier) is None
    assert digest.register_link("https://example.us", "D-7") is None
    assert digest.register_page(origin, "roadmap").url == f"{origin}/#/roadmap"
    assert digest.register_page(origin, "decisions").url == f"{origin}/"
    assert digest.register_page(origin, "../other") is None


def cli_args(state):
    return ["digest", "--card", "v2", "--team", "platform", "--state-dir", str(state.team_root.parent.parent)]


def test_combined_artifacts_run_without_v1_fields(state, graph, capsys, monkeypatch):
    state.write_json("roadmap-state.json", {"team": "platform", "generated_at": STAMP, "graph": graph})
    state.write_text("preview-decisions.json", "unreadable fixture")
    monkeypatch.setattr(cli, "clock", lambda: NOW + timedelta(days=3))
    args = ["--slack-blocks-file", "sample.json", "--preview-html", "sample.html"]
    assert cli.main(cli_args(state) + args) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["artifacts"] == 2 and data["verdict"] == "off_track"
    assert "sample" not in json.dumps(data)
    assert validate_message(state.read_json("sample.json")["parent"], parent=True)
    assert "approximation of Slack" in state.read_bytes("sample.html").decode()
    monkeypatch.setattr(cli, "render_card_html", lambda *a: (_ for _ in ()).throw(ValueError("render failed")))
    assert cli.main(cli_args(state) + ["--slack-blocks-file", "another.json", "--preview-html", "another.html"]) == 1
    assert not (state.team_root / "another.json").exists()


@pytest.mark.parametrize("options", [
    ["--slack-blocks-file", "ROADMAP-STATE.JSON"], ["--preview-html", "bad.json"],
    ["--slack-blocks-file", "same.json", "--preview-html", "SAME.JSON"],
    ["--slack-blocks-file", "../bad.json"], ["--preview-html", "bad/preview.html"],
])
def test_artifact_path_guards(state, options):
    assert cli.main(cli_args(state) + options) == 2


def test_preview_refuses_live_or_implicit_root(state, monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_STATE_DIR", str(state.team_root.parent.parent))
    artifact = ["--preview-html", "sample.html"]
    assert cli.main(cli_args(state) + artifact) == 2
    assert cli.main(cli_args(state)[:-2] + artifact) == 2


def test_full_hash_is_verified_before_proof(state, graph):
    [signal] = load(state, graph, signal_finding(meetings(state)())).signals
    saved = state.read_json("drift-report.json")
    citation = saved["findings"][0]["citations"][0]
    old = citation["transcript_sha256"]
    citation["transcript_sha256"] = old[:10] + ("0" if old[10] != "0" else "1") + old[11:]
    state.write_json("drift-report.json", saved)
    reloaded = drift.load_signals(signal_snapshot(graph), state, FOLDER, None, graph)
    assert reloaded.rejected == 1 and not reloaded.signals
    assert signal.facts[0].sha256.startswith(citation["transcript_sha256"][:10])
    _, replies, _ = render(graph, signal_set=reloaded)
    assert "*Proof*" not in all_text(replies)


def test_collapsed_view_distinguishes_repos_batch_members_and_signal_targets(graph, monkeypatch):
    other = "example-org/other#801"
    graph["prs"][other] = graph["prs"][key(801)] | {"repo": "example-org/other", "key": other}
    fact = signals.CitationFact("file-example", "a"*64, 0, 10, "801 is late", STAMP[:10], "Dev Example",
                                "dev example", frozenset({key(801)}), False)
    findings = signal_finding({"type": "transcript", "transcript_file_id": fact.file_id, "start_char": 0,
                               "end_char": 10, "speaker": "Dev Example"})
    signal = signals.Signal("example", findings, (fact,), (STAMP[:10], NOW, "file-example"),
                            (key(801),), True, key(801), None, False, True)
    follow = actions.Action("follow-up", "signal:example", ("lead-a",), 1, 1, 1,
                            refs=(key(801),), signals=("example",))
    track = actions.Action("track", "author:dev-b", ("lead-a",), 1, 1, 1, refs=(other,),
                           facts=(("author", "dev-b"),))
    members = [actions.Action("decide", k, ("dev-b",), 1, 1, 1) for k in ("D-1", "D-2", "D-3")]
    batch = actions.Action("decide", "batch:dev-b:P1:other", ("dev-b",), 1, 1, 1, members=tuple(members))
    decision = actions.Action("decide", "D-12", ("dev-b",), 1, 1, 1,
                              refs=(other,), facts=(("frees_prs", 1),))
    monkeypatch.setattr(actions, "rank", lambda *a, **k: [follow, follow, track, decision, batch])
    parent, _, _ = render(graph, signal_set=drift.SignalSet((signal,), 0, 0, 0, ()))
    rows = text(parent["blocks"][1]).splitlines()[1:]
    assert "see action 1" in rows[1] and not LINK.search(rows[1])
    assert [label for _, label in LINK.findall("\n".join(rows)) if "#801" in label] == ["#801", "other#801"]
    assert "frees 1 PR" in rows[3]
    target_cells = [row[-1] for row in cells(parent) if row[0] in ("Example milestone 101", "Example milestone 102")]
    assert len(target_cells) == 2
    assert target_cells[0].startswith("action 5") and target_cells[1].startswith("actions 1, 5")
    assert all("D-3" not in cell for cell in target_cells)


def test_fallback_rechecks_signal_wording_at_the_final_excerpt(graph, monkeypatch):
    # Position a longer TLD across the fallback boundary.
    fact = signals.CitationFact("file-example", "a"*64, 0, 12, "Example work", STAMP[:10], None, None,
                                frozenset(), False)
    candidate = signal_finding({"type": "transcript", "transcript_file_id": fact.file_id,
                                "start_char": 0, "end_char": 12, "speaker": "Dev Example"},
                               about=[], recommended_action="a"*130+" example.usage " + "z"*25, topic="Example")
    signal = signals.Signal("example", candidate, (fact,), (STAMP[:10], NOW, "file-example"),
                            (), True, None, None, True, False)
    follow = actions.Action("follow-up", "signal:example", ("a"*39, "b"*39, "c"*39), 0, 1, 1,
                            signals=("example",))
    monkeypatch.setattr(actions, "rank", lambda *a, **k: [follow])
    original = signals.Signal.wording
    limits = []

    def checked(self, node_link, limit):
        limits.append(limit)
        return original(self, node_link, limit)

    monkeypatch.setattr(signals.Signal, "wording", checked)
    parent, _, _ = render(graph, signal_set=drift.SignalSet((signal,), 0, 0, 0, ()))
    assert len(parent["text"]) <= 300 and "First: " in parent["text"]
    assert min(limits) < 160
    assert "example.us" not in all_text(parent)
    assert "example․usage" in text(parent["blocks"][1])


def test_proof_excerpt_guards_a_domain_completed_by_clipping(graph, monkeypatch):
    # The quote is cut after ".us", so the guard must inspect the displayed excerpt.
    quote = "x"*149 + " example.usage"
    fact = signals.CitationFact("file-example", "a"*64, 0, len(quote), quote, STAMP[:10], "Example",
                                "example", frozenset({key(805)}), False)
    candidate = signal_finding({"type": "transcript", "transcript_file_id": fact.file_id, "start_char": 0,
                                "end_char": len(quote), "speaker": "Example"})
    signal = signals.Signal("example", candidate, (fact,), (STAMP[:10], NOW, "file-example"),
                            (key(805),), True, key(805), None, False, True)
    follow = actions.Action("follow-up", "signal:example", ("lead-a",), 1, 1, 1,
                            refs=(key(805),), signals=("example",))
    monkeypatch.setattr(actions, "rank", lambda *a, **k: [follow])
    graph["epics"]["R-101"]["title"] = "x"*49 + " example.usage"
    parent, replies, urls = render(graph, signal_set=drift.SignalSet((signal,), 0, 0, 0, ()))
    assert "example․us…" in cells(parent)[1][0]
    assert "example․us…" in all_text(replies)
    assert "example.us" not in card.render_card_html(parent, replies, urls)


def test_failed_and_old_graphs_have_zero_counts_and_one_table(graph, state, monkeypatch, capsys):
    graph["error"] = "secret graph error"
    monkeypatch.setattr(cli, "clock", lambda: NOW)
    for expected_code in ("the roadmap graph could not be built", "this snapshot is 4 h old, limit 3 h"):
        snapshot = {"team": "platform", "generated_at": STAMP, "graph": graph}
        state.write_json("roadmap-state.json", snapshot)
        argv = cli_args(state)
        assert cli.main(argv + ["--summary-only", "--bot-safe"]) == 0
        response = capsys.readouterr()
        assert not response.err
        counts = json.loads(response.out)
        assert counts["verdict"] == "unknown" and counts["status"] == "warning"
        assert all(counts[k] == 0 for k in ("gates_overdue", "epics_open", "actions_p0", "actions_p1",
                                            "actions_p2", "signals", "signals_rejected"))
        rendered = release_graph.effective(graph, cli.clock())
        parent, _, _ = card.build_card(rendered, config(), cli.clock())
        assert expected_code in text(parent["blocks"][0])
        assert len(cells(parent)) == 2
        graph["error"] = None
        monkeypatch.setattr(cli, "clock", lambda: NOW + timedelta(hours=4))


def test_trim_reaches_last_action_then_refuses_oversize_parent(graph, monkeypatch):
    checked = []

    def tiny(payload, *, parent=False):
        if parent:
            groups = [b for b in payload["blocks"] if b["type"] == "container"]
            checked.append(groups)
            raise card.InvalidBlocks("Artificial limit")
        return validate_message(payload)

    monkeypatch.setattr(card, "validate_message", tiny)
    with pytest.raises(card.InvalidBlocks, match="Artificial limit"):
        render(graph)
    action_sizes = [len(g[0]["child_blocks"]) if g else 0 for g in checked if len(g) <= 1]
    assert action_sizes == [6, 5, 4, 3, 2, 1, 0]
