import json
from dataclasses import replace

import pytest

from dash_roadmap import cli, digest, slack


def test_orca_card_schema_and_exact_fallback_boundary():
    def card(length):
        return {"title": "x", "blocks": [{"type": "text", "text": "x" * 2998}] * 12
                + [{"type": "text", "text": "x" * length}]}

    digest.validate_orca_card(card(2997))
    with pytest.raises(ValueError):
        digest.validate_orca_card(card(2998))
    for blocks in ([], [{"type": "text", "text": "ok", "muted": False}],
                   [{"type": "divider", "extra": True}], [{"type": "divider"}] * 50):
        with pytest.raises(ValueError):
            digest.validate_orca_card({"title": "x", "blocks": blocks})
    digest.validate_orca_card({"title": "😀" * 150, "blocks": [{"type": "divider"}]})


def test_target_specific_entities_and_autolinks():
    assert digest.plain("A & B", target="markdown") == "A & B"
    assert digest.plain("A &amp; B", target="markdown") == "A &amp; B"
    assert digest.plain("A & B", target="slack") == "A &amp; B"
    safe = digest.plain("HT\u200bTPS://EXAMPLE.COM X_Y@" "OTHER.ORG <!channel>", target="markdown")
    assert safe == "HTTPS∶//EXAMPLE․COM X＿Y＠OTHER․ORG ‹!channel›"
    assert digest.plain(" A &\tB (testing) [now] * <x>\0 ", target="plain") == "A & B (testing) [now] ＊ ‹x›"


def test_card_plain_title_and_field_labels(platform, state):
    from test_sync_digest import drift_fixture

    snapshot = drift_fixture(platform, state)
    snapshot["gates"][0]["name"] += " & Review"
    snapshot["active_gates"][0] = snapshot["gates"][0]["name"]
    config = replace(platform, display_name="Dash & Platform [Testing]")
    model = digest.DigestModel(snapshot, config)
    title = "Dash & Platform [Testing] · v5.2 Roadmap"
    label = "5.2 Testing (Dec 15) & Review"

    card, _ = digest.render_orca_card(model)
    assert card["title"] == title
    assert card["blocks"][0]["fields"][0]["label"] == label
    payload, _ = digest.render_slack_blocks(model)
    assert payload["blocks"][0]["text"] == {"type": "plain_text", "text": title}
    assert payload["blocks"][2]["fields"][0]["text"].startswith("*5.2 Testing (Dec 15) &amp; Review*\n")
    preview = digest.render_preview_html(card, "")
    assert "<h1>Dash &amp; Platform [Testing] · v5.2 Roadmap</h1>" in preview
    assert "<dt>5.2 Testing (Dec 15) &amp; Review</dt>" in preview
    assert '5.2 Testing \\(' not in preview


def test_preview_keeps_plain_field_markdown_literal():
    card = {"title": "**Heading**", "blocks": [
        {"type": "fields", "fields": [{"label": r"QA \[a\]", "value": "**Progress**"}]},
    ]}
    preview = digest.render_preview_html(card, "")
    assert "<h1>**Heading**</h1>" in preview
    assert r"<dt>QA \[a\]</dt>" in preview
    assert "<dd><strong>Progress</strong></dd>" in preview


@pytest.mark.parametrize("flag,name", [
    ("--preview-html", "preview.html"), ("--card-file", "ROADMAP-STATE.json"),
    ("--card-file", "backups/plan.json"),
])
def test_artifact_validation_before_reading_state(capsys, tmp_path, flag, name):
    args = [] if flag == "--preview-html" else ["--state-dir", str(tmp_path)]
    assert cli.main(["digest", "--team", "platform", flag, name, *args]) == 2
    assert not list(tmp_path.iterdir())
    assert capsys.readouterr().err


@pytest.mark.parametrize("kind", ["C", "D"])
def test_message_ref_binding(kind):
    team = "T" + "A" * 8
    channel = kind + "A" * 8
    prefix = f"slack:{team}:{channel}"
    assert slack.validate_slack_message_ref(prefix + ":1.2", team, channel)
    assert slack.validate_slack_message_ref(prefix + ":1.2:3.4", team, channel, expected_thread_ts="1.2")
    for ref in (prefix + ":123%20", prefix + ":١", prefix + ":1.2:bad",
                prefix.replace(channel, "C" + "B" * 8) + ":1.2"):
        assert not slack.validate_slack_message_ref(ref, team, channel)
    if kind == "D":
        root = f"{prefix}:{channel}"
        assert slack.validate_slack_message_ref(root + ":1.2", team, channel)
        assert not slack.validate_slack_message_ref(root, team, channel)
        assert not slack.validate_slack_message_ref(root + ":bad", team, channel)


def test_preview_inspectors_are_inert():
    card = {"title": "<script>", "blocks": [{"type": "text", "text": "A & B"}]}
    preview = digest.render_preview_html(card, "<script>evidence</script>")
    assert "<script>" not in preview
    assert "A &amp; B" in preview
    assert "&lt;script&gt;evidence&lt;/script&gt;" in preview
    assert json.dumps(card, ensure_ascii=False) not in preview


def test_card_limits_count_serialized_bytes_and_trimmed_code_points():
    card = {"title": " \ufeff" + "😀" * 150 + " ", "blocks": [{"type": "divider"}] * 49}
    assert digest.validate_orca_card(card) == 150 + 49 * 4
    with pytest.raises(ValueError):
        digest.validate_orca_card(card | {"subtitle": "ok"})
    with pytest.raises(ValueError):
        digest.validate_orca_card(card | {"title": "\ufeff\u00a0"})
    for links in (
        [{"label": "x", "url": "javascript:alert(1)"}],
        [{"label": "x" * 76, "url": "https://github.com"}],
        [{"label": "x", "url": "https://github.com"}] * 26,
    ):
        with pytest.raises(ValueError):
            digest.validate_orca_card({"title": "x", "blocks": [{"type": "links", "links": links}]})
    # Zod uses trimmed lengths, while the file limit counts the original encoding.
    with pytest.raises(ValueError, match="payload budget"):
        digest.validate_orca_card({"title": "x", "blocks": [{"type": "text", "text": " " * 262_144 + "x"}]})


def test_evidence_packs_individual_items_after_escaping_and_keeps_proofs():
    proof = digest.Proof("private_meeting_id", "f" * 64, 15, 1015)
    quote = digest.Row(("“", digest.Prose("&" * 1000 + "\nnext line", multiline=True), "” · ", proof))
    model = digest.EvidenceModel({"drift": [quote] * 8})
    packed = digest.render_evidence_slack(model)
    assert len(packed.chunks) == 5
    assert packed.retained_counts == {"drift": 5} and packed.omitted_counts == {"drift": 3}
    for chunk in packed.chunks:
        assert len(chunk.encode()) <= 3850
        assert "`private_meeting_id`" in chunk and "`sha256:" + "f" * 64 + "`" in chunk
        assert "truncated; see local state" in chunk
        assert "&amp;" in chunk and "&amp;amp;" not in chunk
    assert "3 drift" in packed.chunks[-1]


def test_slack_evidence_stops_after_first_overflowing_decision():
    decisions = [digest.Row((f"D-{index} ", "x" * 3000)) for index in range(1, 6)]
    decisions += [digest.Row(("D-6 ", "x" * 1000)), digest.Row(("D-7 short",))]
    evidence = digest.EvidenceModel({
        "decisions": decisions,
        "done_epics": [digest.Row(("Done detail",))],
        "unmapped_owners": [digest.Row(("Owner detail",))],
    })
    packed = digest.render_evidence_slack(evidence)
    assert len(packed.chunks) == 5
    assert packed.retained_counts == {"decisions": 5}
    assert packed.omitted_counts == {"decisions": 2, "done_epics": 1, "unmapped_owners": 1}
    assert "D-5" in packed.chunks[-1]
    assert "D-7 short" not in packed.chunks[-1]


def test_markdown_cascade_caps_large_decision_list_and_counts_local_only():
    link = digest.TrustedLink("https://decisions.services.dash.org/#/d/D-1", "D-1")
    decisions = [digest.Row((f"• rank {i} ", link, " · ", digest.Prose("⚠" * 40))) for i in range(220)]
    evidence = digest.EvidenceModel({
        "decisions": decisions, "done_epics": [digest.Row(("One done epic",))],
        "unmapped_owners": [digest.Row(("One unmapped owner",))],
    })
    packed = digest.render_evidence_markdown(evidence)
    assert len(packed.chunks[0].encode()) <= 11_500
    retained = packed.retained_counts["decisions"]
    assert 0 < retained < 220 and packed.omitted_counts["decisions"] == 220 - retained
    assert packed.omitted_counts["done_epics"] == packed.omitted_counts["unmapped_owners"] == 1
    assert f"rank {retained - 1} " in packed.chunks[0] and f"rank {retained} " not in packed.chunks[0]
    large_metadata = digest.EvidenceModel({"attention": [digest.Row(("x" * 4001,))]})
    only = digest.render_evidence_markdown(large_metadata)
    assert only.retained_counts == {} and only.omitted_counts == {"attention": 1}
    assert only.chunks[0].startswith("Full evidence exceeds thread budget; omitted: 1 attention")


@pytest.mark.parametrize(("kind", "failure"), [
    ("C", "wrong_channel"), ("C", "queued"), ("C", "invalid_reply"), ("C", "success"),
    ("D", "success"), ("D", "invalid_reply"), ("D", "missing_dm_ts"),
])
def test_orca_post_validates_envelopes_and_cleans_outbox(state, kind, failure):
    import stat
    from concurrent.futures import ThreadPoolExecutor

    team, channel = "T" + "A" * 8, kind + "A" * 8
    target = f"slack:{team}:{channel}"
    main_ref = f"{target}:{channel}:1.2" if kind == "D" else f"{target}:1.2"
    if failure == "missing_dm_ts":
        main_ref = f"{target}:{channel}"
    reply_ref = f"{target}:1.2:3.4"
    wrong_channel = f"slack:{team}:G{'A' * 8}:1.2"
    wrong_thread = f"{target}:1.3:3.4"

    class Fake:
        def __init__(self):
            self.calls = []

        def post(self, ref, flag, path):
            self.calls.append((ref, flag, path))
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            if flag == "--card-file":
                assert ref == target and json.loads(path.read_text()) == card
                result = {"target": {"ref": wrong_channel if failure == "wrong_channel" else main_ref},
                          "queued": failure == "queued"}
            else:
                assert ref == main_ref and path.read_text() == "Evidence"
                result = {"target": {"ref": wrong_thread if failure == "invalid_reply" else reply_ref}}
            return {"ok": True, "result": result | {"notices": ["sentinel"]}, "label": "sentinel"}

    card = {"title": "Roadmap", "blocks": [{"type": "divider"}]}

    def run():
        fake = Fake()
        result = slack.post_orca_slack(state, target, card, "Evidence", client=fake)
        assert "sentinel" not in str(result) and wrong_channel not in str(result) and wrong_thread not in str(result)
        if failure in {"wrong_channel", "missing_dm_ts"}:
            assert result["error_code"] == "slack_invalid_post_ref" and result["main_posted"] == "uncertain"
            assert "main_ref" not in result
        elif failure == "queued":
            assert result["error_code"] == "slack_main_queued_unverifiable" and result["main_posted"] is True
        elif failure == "invalid_reply":
            assert result["error_code"] == "slack_reply_failed" and result["evidence_posted"] == "uncertain"
        else:
            assert result["ok"] and result["evidence_ref"] == reply_ref
        assert len(fake.calls) == (1 if failure in {"wrong_channel", "queued", "missing_dm_ts"} else 2)
        return [path for _, _, path in fake.calls]

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = list(executor.map(lambda _: run(), range(2)))
    assert set(first).isdisjoint(second)
    assert not list((state.team_root / "outbox").iterdir())


def test_orca_post_prevalidates_and_stops_on_generation_failure(state):
    target = "slack:T" + "A" * 8 + ":C" + "A" * 8
    card = {"title": "Roadmap", "blocks": [{"type": "divider"}]}

    class NeverPost:
        def post(self, *args):
            pytest.fail("A malformed payload must be rejected before contacting Orca")

    with pytest.raises(ValueError):
        slack.post_orca_slack(state, target, card, "x" * 11_501, client=NeverPost())
    with pytest.raises(ValueError):
        slack.post_orca_slack(state, target, card | {"blocks": []}, "Evidence", client=NeverPost())
    assert not state.team_root.exists()


def test_subprocess_envelopes_and_stderr_are_data_only(tmp_path, capsys):
    command = tmp_path / "orca-stub"
    command.write_text(
        '#!/bin/sh\nprintf "%s\\n" "stderr-sentinel" >&2\n'
        'printf "%s\\n" \'{"ok":false,"error":{"message":"stdout-sentinel"}}\'\n')
    command.chmod(0o700)
    envelope = slack.OrcaSlackClient(str(command)).post("destination", "--card-file", tmp_path)
    assert envelope["ok"] is False
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_signal_exit_after_orca_starts_is_uncertain(state, tmp_path):
    command = tmp_path / "orca-stub"
    command.write_text('#!/bin/sh\nkill -TERM "$$"\n')
    command.chmod(0o700)
    target = "slack:T" + "A" * 8 + ":C" + "A" * 8
    card = {"title": "Roadmap", "blocks": [{"type": "divider"}]}
    result = slack.post_orca_slack(state, target, card, "Evidence", client=slack.OrcaSlackClient(str(command)))
    assert result["main_posted"] == "uncertain"
    assert not result["evidence_attempted"]


def test_bot_safe_binding_and_preview_refusal(capsys, state, platform, monkeypatch):
    from test_sync_digest import drift_fixture

    drift_fixture(platform, state)
    target = "slack:T" + "A" * 8 + ":C" + "A" * 8
    monkeypatch.setenv("DASH_ROADMAP_SLACK_ORCA_TARGET", target)
    args = ["digest", "--team", "platform", "--state-dir", str(state.team_root.parent.parent), "--bot-safe"]
    monkeypatch.setattr(cli, "post_orca_slack", lambda *args: pytest.fail("No Slack delivery allowed"))
    assert cli.main([*args, "--post-orca-slack", "--orca-target", target.replace(":C", ":G")]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ok": False, "error_code": "invalid_arguments"}
    assert not captured.err
    assert cli.main([*args, "--preview-html", "preview.html"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ok": False, "error_code": "bot_safe_unsupported"}
    assert not captured.err


def test_preview_live_root_and_artifact_aliases_fail_before_writes(capsys, state, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    live = tmp_path / ".dash-roadmap"
    base = ["digest", "--team", "platform", "--preview-html", "preview.html"]
    assert cli.main([*base, "--state-dir", str(live)]) == 2
    assert cli.main([*base, "--state-dir", str(live / "nested")]) == 2
    runtime = str(state.team_root.parent.parent)
    assert cli.main([*base, "--state-dir", runtime,
                     "--out-file", "same.md", "--evidence-file", "SAME.md"]) == 2
    assert cli.main([*base, "--state-dir", runtime, "--evidence-file", "backups/notes.md"]) == 2
    assert not live.exists() and not state.team_root.exists()
    assert "isolated state root" in capsys.readouterr().err


def test_offline_preview_recomputes_legacy_signals_and_keeps_full_verified_proofs(platform, state, capsys):
    import hashlib

    from test_sync_digest import FOLDER, drift_fixture

    from dash_roadmap.drive_transcripts import GOOGLE_DOC

    snapshot = drift_fixture(platform, state)
    snapshot["generated_at"] = "2026-12-21T08:11:54Z"
    snapshot.pop("board_freshness")
    snapshot.pop("decisions")
    snapshot["pr_hygiene"].pop("missing_prs_exceeded")
    snapshot["pr_hygiene"]["missing_prs_count"] = 5
    snapshot["totals"]["open_prs"] = 205
    testing = [epic for epic in snapshot["epics"] if epic["gate"] == platform.active_gates[0]]
    for epic in testing[:7]:
        epic.update(status="Done", health="On Track")
    for epic in testing[7:]:
        epic.update(status="In Progress", health="On Track")
    testing[-1]["issue_number"] = 7013
    release = next(epic for epic in snapshot["epics"] if epic["gate"] == platform.active_gates[1])
    release.update(issue_number=7014, status="Todo", health="On Track")
    outside = next(epic for epic in snapshot["epics"] if epic["key"] == "5.3/native-randomness")
    outside.update(status="In review / testing", health="At Risk")
    state.write_json("roadmap-state.json", snapshot)

    identifier = "fixture_standup_id"
    quote = "A & B agreed to follow up.\nThe next step is to schedule testing."
    raw = quote.encode()
    digest_value = hashlib.sha256(raw).hexdigest()
    cursor = state.read_json("drive-cursor.json")
    cursor["files"][identifier] = {"name": "Standup", "mime_type": GOOGLE_DOC, "sha256": digest_value,
                                   "modified_time": "2026-12-15T09:00:00Z", "byte_size": len(raw),
                                   "saved_file": f"transcripts/{identifier}.txt"}
    state.write_json("drive-cursor.json", cursor)
    state.write_bytes(f"transcripts/{identifier}.txt", raw)
    citation = {"type": "transcript", "transcript_file_id": identifier, "transcript_sha256": digest_value,
                "speaker": "Fixture speaker", "quote": quote, "start_char": 0, "end_char": len(quote)}
    report = state.read_json("drift-report.json")
    report["snapshot_generated_at"] = snapshot["generated_at"]
    report["findings"] = [
        {"classification": "on_plan" if index > 3 else "slipping", "summary": f"Verified finding {index}",
         "recommended_action": f"Schedule testing for item {index}. HTTPS://INVALID.EXAMPLE",
         "citations": [citation]} for index in range(10)
    ]
    state.write_json("drift-report.json", report)
    fixture = {"fetched_at": "2026-12-15T13:00:00Z", "items": [], "roadmap": {"categories": [], "uncategorized": []}}
    for identifier_, issue, level in [("D-49", 7014, "critical"), ("D-30", 7013, "medium")]:
        fixture["items"].append({"level": level, "decision": {"id": identifier_, "visibility": "team",
                                                            "status": {"state": "needsYou"}, "question": "Set a limit?"}})
        fixture["roadmap"]["uncategorized"].append({"epic": {"anchor": {"repo": "dashpay/platform", "number": issue}},
                                                   "inTheWay": {"decisions": [identifier_]}})
    state.write_json("preview-decisions.json", fixture)

    args = ["digest", "--team", "platform", "--state-dir", str(state.team_root.parent.parent), "--include-drift",
            "--card-file", "card.json", "--evidence-file", "evidence.md", "--preview-html", "preview.html"]
    names = ["card.json", "evidence.md", "preview.html"]
    assert cli.main(args) == 0 and not capsys.readouterr().err
    files = [state.read_bytes(name) for name in names]
    assert cli.main(args) == 0
    assert files == [state.read_bytes(name) for name in names]
    assert state.read_json("roadmap-state.json") == snapshot
    assert state.read_json("drift-report.json") == report
    assert state.read_json("drive-cursor.json") == cursor and cursor["folder_id"] == FOLDER

    card, evidence, preview = [payload.decode() for payload in files]
    digest.validate_orca_card(json.loads(card))
    for signal in ("7/9 done", "2 overdue", "5 pending", "Native randomness",
                   "Outside active gates (flagged)", "10 drift findings", "First snapshot (baseline set)"):
        assert signal in card and signal in preview
    assert "/#/d/D-49) · Set a limit? · [#7014]" in card
    assert "/#/d/D-30) · Set a limit? · [#7013]" in card
    assert card.index("/#/d/D-49) · Set") < card.index("/#/d/D-30) · Set")
    assert f"https://docs.google.com/document/d/{identifier}" in card
    assert "INVALID․EXAMPLE" in card and "https://INVALID.EXAMPLE" not in card
    assert quote not in card and quote in evidence
    assert evidence.count(f"`{identifier}`") == evidence.count(f"`sha256:{digest_value}`") == 10
    assert "&amp;amp;" not in preview and "truncated; see local state" not in evidence


def test_card_counts_only_blockers_retained_in_the_thread(platform, state):
    from test_sync_digest import drift_fixture

    snapshot = drift_fixture(platform, state)
    rows = [{"id": f"D-{i}", "level": "high", "status": "needsYou", "blocks_release": False,
             "blocks_active_gate": True, "question": f"Choose an option {'x' * 73}?", "epic_keys": [],
             "pr_keys": ["dashpay/platform#7034"]} for i in range(1, 221)]
    snapshot["decisions"] = {"available": True, "items": list(reversed(rows)) + [
        rows[0] | {"id": "D-900", "level": "critical", "blocks_active_gate": False},
    ], "other_scoped_open_count": 1}
    card, packed = digest.render_orca_card(digest.DigestModel(snapshot, platform))
    block = next(row["text"] for row in card["blocks"] if row.get("text", "").startswith("**Open Blocking Decisions**"))
    retained, omitted = packed.retained_counts["decisions"], packed.omitted_counts["decisions"]
    assert retained + omitted == 215 and retained and omitted
    assert f"+{retained} more active blocking in thread, +{omitted} in local state" in block
    assert "1 other scoped open" in block
    assert "D-900" not in block and "D-900" not in packed.chunks[0]
    assert block.index("[D-1]") < block.index("[D-5]")
    assert packed.chunks[0].index("[D-6]") < packed.chunks[0].index("[D-7]")


def test_card_excerpts_an_oversized_first_epic_and_decision(platform, state):
    from test_sync_digest import drift_fixture

    snapshot = drift_fixture(platform, state)
    epic = next(epic for epic in snapshot["epics"] if epic["gate"] in snapshot["active_gates"])
    epic.update(title="Review " + "&" * 500, status="In Progress", health_stale=True)
    questions = [
        {"id": identifier, "level": "high", "status": "needsYou", "blocks_release": False,
         "blocks_active_gate": True, "question": question, "epic_keys": [], "pr_keys": []}
        for identifier, question in [("D-1", "Review " + "x" * 1500), ("D-2", "Schedule testing")]
    ]
    snapshot["decisions"] = {"available": True, "items": questions}
    config = replace(platform, github=platform.github | {"project_number": 42})
    model = digest.DigestModel(snapshot, config)

    payload, packed = digest.render_slack_blocks(model)
    attention = next(block["text"]["text"] for block in payload["blocks"]
                     if isinstance(block.get("text"), dict) and "*Needs Attention*" in block["text"]["text"])
    assert "Review &amp;" in attention and "truncated; see local state" in attention
    assert "No attention epics to display." not in attention
    assert "Project #42 Health still On Track" in attention
    assert any("stale Health on Project #42" in block.get("text", {}).get("text", "") for block in payload["blocks"])
    decisions = next(block["text"]["text"] for block in payload["blocks"]
                     if isinstance(block.get("text"), dict) and "*Open Blocking Decisions*" in block["text"]["text"])
    assert "|D-1>" in decisions and "truncated; see local state" in decisions
    assert "|D-2>" not in decisions and "D-2" in "\n".join(packed.chunks)


def test_card_distinguishes_overflow_from_empty_sections(platform, state, monkeypatch):
    from test_sync_digest import drift_fixture

    snapshot = drift_fixture(platform, state)
    model = digest.DigestModel(snapshot, platform)
    verbose_epic = digest.Row(("E" * 2500,))
    verbose_takeaway = digest.Row(("T" * 1500,))
    proof = digest.Row(("Drift evidence",))

    monkeypatch.setattr(model, "sections", lambda: (
        [verbose_epic], [], [], [], [], [], [("slipping", verbose_takeaway, proof)], [],
    ))
    card, _ = digest.render_orca_card(model)
    attention, _, action = [block["text"] for block in card["blocks"] if block["type"] == "text"][:3]
    assert "+1 more in thread" in attention
    assert "No attention epics to display." not in attention
    assert "No actions to display." not in action
    assert "drift" in action.lower()


def test_card_names_secondary_actions_when_drift_also_overflows(platform, state, monkeypatch):
    from test_sync_digest import drift_fixture

    model = digest.DigestModel(drift_fixture(platform, state), platform)
    findings = [("slipping", digest.Row((f"Takeaway {i}",)), digest.Row((f"Evidence {i}",))) for i in range(7)]
    monkeypatch.setattr(model, "sections", lambda: (
        [], [], [], [], [], [digest.Row(("Secondary action",))], findings, [],
    ))
    card, _ = digest.render_orca_card(model)
    action = next(block["text"] for block in card["blocks"] if block.get("text", "").startswith("**What to Tackle Next**"))
    assert "+1 more action in thread" in action
    assert "Takeaway 6" not in action


def test_ignored_epics_do_not_warn_in_card_title(platform, state):
    from test_sync_digest import drift_fixture

    snapshot = drift_fixture(platform, state)
    epic = snapshot["epics"][0]
    epic.update(status=platform.status_mapping["ignored"][0], derived_health="Blocked", overdue=True)
    card, _ = digest.render_orca_card(digest.DigestModel(snapshot, platform))
    assert not card["title"].startswith("⚠️")
