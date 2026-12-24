import json

import pytest
from test_decisions import SETTINGS, TOKEN, serve
from test_sync_digest import drift_fixture

from dash_roadmap import cli, decisions, digest, slack


def section(text="x"):
    return {"type": "section", "text": {"type": "mrkdwn", "text": text, "verbatim": True}}


def disclosure(children, title="Details"):
    return {"type": "container", "width": "standard", "is_collapsible": True, "default_collapsed": True,
            "title": {"type": "plain_text", "text": title}, "child_blocks": children}


def table(rows, cols, text="x"):
    return {"type": "table", "rows": [[{"type": "raw_text", "text": text}] * cols for _ in range(rows)]}


def message(blocks):
    return {"text": "Fallback", "blocks": blocks, "parse": "none", "link_names": False,
            "unfurl_links": False, "unfurl_media": False}


@pytest.mark.parametrize("blocks", [
    [table(1, 1)] + [section()] * 39 + [disclosure([section()] * 10)],
    [table(1, 1), disclosure([section()] * 11)],
    [table(1, 1), disclosure([disclosure([section()])])],
    [table(1, 1), disclosure([section()], "x" * 151)],
    [table(1, 1), disclosure([section()]) | {"default_collapsed": False}],
    [table(1, 1), section("x" * 3001)],
    [table(1, 1), {"type": "section", "fields": [{"type": "plain_text", "text": "x"}] * 11}],
    [table(1, 1), {"type": "section", "fields": [{"type": "plain_text", "text": "x" * 2001}]}],
    [table(1, 1), {"type": "header", "text": {"type": "mrkdwn", "text": "title"}}],
    [table(1, 1), {"type": "context", "elements": [{"type": "plain_text", "text": "x"}] * 11}],
    [table(1, 1), {"type": "context", "elements": [{"type": "plain_text", "text": "x" * 3001}]}],
    [table(1, 1), *[section("x" * 3000)] * 14],
    [table(101, 1)], [table(1, 21)], [table(10, 1, "x" * 1001)],
    [table(1, 1), table(1, 1)], [table(1, 1), {"type": "divider"}],
])
def test_native_block_kit_rejects_each_invalid_budget(blocks, monkeypatch):
    monkeypatch.setattr(slack, "http_post", lambda *a: pytest.fail("Malformed payload reached Slack"))
    with pytest.raises(slack.SlackError):
        slack.post_digest(message(blocks), "C" * 9, "test")


def test_native_reply_payload_is_validated_before_the_parent(monkeypatch):
    monkeypatch.setattr(slack, "http_post", lambda *a: pytest.fail("Malformed evidence reached Slack"))
    with pytest.raises(slack.SlackError):
        slack.post_digest(message([table(1, 1)]), "C" * 9, "test", [message([section("x" * 3001)])])


def test_native_block_kit_accepts_inclusive_budget_limits(monkeypatch):
    channel = "C" * 9
    posts = []

    def capture(url, headers, body, limit):
        posts.append(json.loads(body))
        return json.dumps({"ok": True, "channel": channel, "ts": "123.000001"}).encode()

    monkeypatch.setattr(slack, "http_post", capture)
    # 1 table + 38 sections + 1 disclosure + 10 children.
    parent = message([table(100, 20, "xxxxx")] + [section()] * 38 + [disclosure([section()] * 10, "t" * 150)])
    reply = message([section("x" * 3000)] * 13 + [section("z" * 992)])
    assert slack.post_digest(parent, channel, "test", [reply])["evidence_posted"] is True
    assert len(posts) == 2
    assert posts[1]["thread_ts"] == "123.000001"
    assert posts[1]["blocks"] == reply["blocks"]


def sample_model(platform, state):
    snapshot = drift_fixture(platform, state)
    snapshot["gates"][0].update(days_to_gate=-6, epics_done=7, epics_total=9)
    snapshot["gates"][1].update(target_date=None, days_to_gate=None, epics_done=0, epics_total=1)
    snapshot["decisions"] = {"available": False}
    epics = {epic["key"]: epic for epic in snapshot["epics"]}
    snapshot["epics"] = [
        epics["5.2/wallets-and-sdks"] | {"status": "In review / testing", "health": "On Track"},
        epics["5.2/pq-dashpay"] | {"status": "In Progress", "health": "On Track"},
        epics["5.2/limits-and-fees-decisions"] | {"status": "Todo", "derived_health": "At Risk"},
        epics["5.3/native-randomness"] | {"status": "In Progress", "derived_health": "At Risk"},
        epics["5.3/token-market"] | {"status": "In Progress", "derived_health": "Blocked"},
    ]
    for issue, epic in enumerate(snapshot["epics"], 42):
        epic["issue_number"] = issue
    doc = "synthetic_doc_with_underscores"
    citation = {"type": "transcript", "transcript_file_id": doc, "transcript_sha256": "d" * 64, "start_char": 5,
                "end_char": 19, "quote": "Testing & QA.", "speaker": "Test speaker"}
    findings = [
        {"classification": "slipping", "summary": "Dec 15 testing gate is still active, pending QA’s approval.",
         "recommended_action": "Confirm QA’s approval and reschedule.", "citations": [citation]},
        {"classification": "blocked", "summary": "DIP 207 has open comments.",
         "recommended_action": "Assign an owner.", "citations": [citation]},
    ]
    return digest.DigestModel(snapshot, platform, (findings, [], 0), {
        doc: {"mime_type": "application/vnd.google-apps.document", "name": "Standup - 2026/12/21"},
    })


def flatten_text(tree):
    if isinstance(tree, dict):
        return " ".join(flatten_text(value) for value in tree.values())
    if isinstance(tree, list):
        return " ".join(flatten_text(value) for value in tree)
    return tree if isinstance(tree, str) else ""


def test_native_parent_matches_the_approved_structure(platform, state):
    parent, replies = digest.render_slack_blocks(sample_model(platform, state))
    blocks = parent["blocks"]
    assert [b["type"] for b in blocks] == [
        "section", "section", "table", "section", "context", "container", "container", "container",
        "context", "section", "context",
    ]
    assert [len(b["child_blocks"]) for b in blocks if b["type"] == "container"] == [2, 3, 2]
    assert all(b["is_collapsible"] is True and b["default_collapsed"] is True for b in blocks[5:8])
    assert [[c["text"] for c in row] for row in blocks[2]["rows"]] == [
        ["5.2 gate", "Epics done", "Target"], ["Testing", "7 of 9", "Dec 15 · 6d overdue"],
        ["Release", "0 of 1", "Date unset"],
    ]
    assert blocks[1]["text"]["text"].count("<https://") == 1
    assert "Confirm QA’s approval" in blocks[1]["text"]["text"]
    assert "Confirm QA’s approval" in parent["text"] and "Release risk" in parent["text"]
    assert "*" not in parent["text"] and "<https://" not in parent["text"]
    assert parent["text"].endswith("https://github.com/orgs/dashpay/projects/3")
    assert "Register status unavailable" in flatten_text(blocks[4])
    assert "Testing &amp; QA." in flatten_text(blocks[6])
    assert ("https://docs.google.com/document/d/" + "synthetic_doc_with_underscores") in flatten_text(replies)


def test_healthy_decisions_get_a_lead_and_a_counted_disclosure(platform, state):
    model = sample_model(platform, state)
    linked = model.snapshot["epics"][2]["key"]
    rows = [{"id": f"D-{number}", "blocks_active_gate": True, "level": "high", "status": "needsYou",
             "blocks_release": False, "epic_keys": [linked], "pr_keys": [], "question": "Choose a fee."}
            for number in (2, 1, 3)]
    model.snapshot["decisions"] = {"available": True, "anchors_available": True, "error": None, "items": rows}
    parent, _ = digest.render_slack_blocks(model)
    assert "|D-1>" in flatten_text(parent["blocks"][4])
    assert "/issues/44|" in flatten_text(parent["blocks"][4])
    assert parent["blocks"][5]["title"]["text"] == "2 more blocking decisions"
    model.snapshot["decisions"]["items"].pop()
    parent, _ = digest.render_slack_blocks(model)
    assert parent["blocks"][5]["title"]["text"] == "1 more blocking decision"
    model.snapshot["active_release_pr_classification_complete"] = True
    for complete in (True, False):
        model.snapshot["decisions"].update(items=[], anchors_available=complete)
        parent, _ = digest.render_slack_blocks(model)
        label = "0 verified blockers" if complete else "Register status unavailable"
        assert label in flatten_text(parent["blocks"][4])


def test_roadmap_metadata_preserves_verified_blockers(monkeypatch, platform, state):
    model = sample_model(platform, state)
    epics = model.snapshot["epics"]
    epics[2]["issue_number"] = 7014
    shared = {"visibility": "team", "status": {"state": "needsYou"}}
    page = {"items": [
        {"level": "medium", "decision": shared | {"id": "D-49", "question": "Choose a fee."}},
        {"level": "high", "decision": shared | {"id": "D-50", "question": "Approve the PR.", "links": [
            {"direction": "blocks", "target": {"kind": "pullRequest", "repo": "dashpay/platform", "number": 100}},
        ]}},
    ], "nextCursor": None}
    roadmap = {"categories": [], "uncategorized": [{
        "epic": {"anchor": {"repo": "dashpay/platform", "number": 7014}},
        "inTheWay": {"decisions": ["D-49"]},
    }], "uncategorizedRollup": {}, "lastGrouping": None}
    serve(monkeypatch, page, roadmap)
    result = decisions.read_decisions(SETTINGS, environ=TOKEN)
    model.snapshot["decisions"] = decisions.scope_decisions(result, platform, epics, {"dashpay/platform#100"})

    parent, _ = digest.render_slack_blocks(model)
    lead = flatten_text(parent["blocks"][4])
    assert "Blocking decisions" in lead and "|D-50>" in lead and "/pull/100|" in lead
    assert "|D-49>" not in lead and "Register status unavailable" not in flatten_text(parent)
    more = parent["blocks"][5]
    assert more["type"] == "container" and more["is_collapsible"] and more["default_collapsed"]
    assert more["title"]["text"] == "1 more blocking decision"
    assert "|D-49>" in flatten_text(more["child_blocks"]) and "/issues/7014|" in flatten_text(more["child_blocks"])
    assert result["available"] and result["anchors_available"]
    assert {item["id"]: item.get("anchors") for item in result["items"]} == {
        "D-49": [("dashpay/platform", 7014)], "D-50": None,
    }


@pytest.mark.parametrize("complete", [False, None], ids=["incomplete", "missing"])
def test_empty_blockers_require_complete_pr_classification(platform, state, complete):
    model = sample_model(platform, state)
    model.snapshot["decisions"] = {"available": True, "anchors_available": True, "error": None, "items": []}
    if complete is None:
        model.snapshot.pop("active_release_pr_classification_complete", None)
    else:
        model.snapshot["active_release_pr_classification_complete"] = complete
    parent, _ = digest.render_slack_blocks(model)
    assert "Register status unavailable" in flatten_text(parent["blocks"][4])
    assert "0 verified blockers" not in parent["text"]


def test_native_slack_offline_artifact_includes_verified_decisions(platform, state):
    model = sample_model(platform, state)
    state.write_json("roadmap-state.json", model.snapshot)
    state.write_json("preview-decisions.json", {
        "fetched_at": "2026-12-15T13:00:00Z",
        "items": [{"level": "high", "decision": {
            "id": "D-1", "visibility": "team", "status": {"state": "needsYou"}, "question": "Set a limit?",
        }}],
        "roadmap": {"categories": [], "uncategorized": [{
            "epic": {"anchor": {"repo": "dashpay/platform", "number": 44}},
            "inTheWay": {"decisions": ["D-1"]},
        }]},
    })
    root = str(state.team_root.parent.parent)
    assert cli.main(["digest", "--team", "platform", "--state-dir", root,
                     "--slack-blocks-file", "latest-slack-blocks.json"]) == 0
    parent = state.read_json("latest-slack-blocks.json")["parent"]
    decisions = flatten_text(parent["blocks"][4])
    assert "|D-1>" in decisions and "/issues/44|" in decisions and "Set a limit?" in decisions


@pytest.mark.parametrize(("problem", "warning"), [
    ("stale", "drift report is stale for this roadmap snapshot"),
    ("rejected", "1 drift findings were rejected during analysis"),
])
def test_native_slack_offline_artifact_reports_drift_warnings(platform, state, problem, warning):
    drift_fixture(platform, state)
    report = state.read_json("drift-report.json")
    if problem == "stale":
        report["snapshot_generated_at"] = "2026-12-01T12:00:00Z"
    else:
        report["rejected_findings"] = [{}]
    state.write_json("drift-report.json", report)
    root = str(state.team_root.parent.parent)
    assert cli.main(["digest", "--team", "platform", "--state-dir", root, "--include-drift",
                     "--slack-blocks-file", "latest-slack-blocks.json"]) == 0
    bundle = state.read_json("latest-slack-blocks.json")
    parent = bundle["parent"]
    assert len(parent["blocks"]) == 11
    assert "Board freshness" in flatten_text(parent["blocks"][8])
    assert warning in flatten_text(parent["blocks"][8]) and warning in parent["text"]
    assert bool(bundle["replies"]) == (problem == "rejected")


def test_native_evidence_clamps_negative_pr_age(platform, state):
    model = sample_model(platform, state)
    finding = model.drift[0][0] | {"citations": [
        {"type": "snapshot", "pr_key": "dashpay/platform#42", "stage": "review", "age_hours": -1},
    ]}
    model.drift = ([finding], [], 0)
    _, replies = digest.render_slack_blocks(model)
    assert "review · 0h" in flatten_text(replies)


def test_evidence_splits_at_finding_boundaries_with_intact_proofs(platform, state):
    model = sample_model(platform, state)
    citation = model.drift[0][0]["citations"][0]
    finding = model.drift[0][0]
    findings = [finding | {"summary": f"FINDING {index:02}", "citations": [citation]} for index in range(40)]
    model.drift = (findings, [], 0)
    _, replies = digest.render_slack_blocks(model)
    assert len(replies) > 1
    entire_thread = []
    for reply in replies:
        blocks = reply["blocks"]
        assert 0 < len(blocks) <= 50 and [b["type"] for b in blocks] == ["section", "context"] * (len(blocks) // 2)
        for body, proof in zip(blocks[::2], blocks[1::2]):
            entire_thread.append(body["text"]["text"])
            assert "Testing &amp; QA." in flatten_text(proof)
            assert "synthetic_doc_with_underscores" in flatten_text(proof)
            assert "chars 5–19" in flatten_text(proof) and "d" * 64 in flatten_text(proof)
    assert len(entire_thread) == 40
    assert all(f"FINDING {index:02}" in body for index, body in enumerate(entire_thread))


def test_native_slack_offline_artifact_refuses_default_root_and_bot_safe(capsys, state, platform, monkeypatch):
    drift_fixture(platform, state)
    root = str(state.team_root.parent.parent)
    args = ["digest", "--team", "platform", "--slack-blocks-file", "latest-slack-blocks.json"]
    assert cli.main(args) == 2
    assert cli.main([*args, "--state-dir", root, "--bot-safe"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ok": False, "error_code": "bot_safe_unsupported"}
    monkeypatch.setattr(slack, "http_post", lambda *a: pytest.fail("Offline artifact reached Slack"))
    assert cli.main([*args, "--state-dir", root, "--include-drift"]) == 0
    artifact = state.read_json("latest-slack-blocks.json")
    assert artifact["parent"]["blocks"][2]["type"] == "table" and artifact["replies"]
    assert "thread_ts" not in artifact["replies"][0]


def test_native_delta_uses_comparable_gate_and_status(platform, state):
    model = sample_model(platform, state)
    snapshot = model.snapshot
    epic = snapshot["epics"][0]
    epic["status"] = "Done"
    snapshot["delta"] = {"baseline_generated_at": "2026-12-20T08:00:00Z",
                         "compared_fields": {"gate": True, "status": True},
                         "epic_changes": {epic["key"]: {"status": {"before": "Todo", "after": "Done"}}}}
    parent, _ = digest.render_slack_blocks(model)
    assert parent["blocks"][2]["rows"][1][1]["text"] == "7 of 9 (+1 since prior snapshot)"
    snapshot["delta"]["compared_fields"]["gate"] = False
    parent, _ = digest.render_slack_blocks(model)
    assert parent["blocks"][2]["rows"][1][1]["text"] == "7 of 9"


def test_untrusted_prose_is_escaped_once_without_touching_proof_urls(platform, state):
    model = sample_model(platform, state)
    hostile = "QA & operations <standup> HTTPS://LINK.EXAMPLE EMAIL@" "OTHER.EXAMPLE"
    model.drift[0][0]["summary"] += " " + hostile
    model.drift[0][0]["citations"][0]["quote"] = hostile
    parent, replies = digest.render_slack_blocks(model)
    output = flatten_text(parent) + flatten_text(replies)
    assert "QA &amp; operations &lt;standup&gt;" in output
    assert "HTTPS∶//LINK․EXAMPLE EMAIL＠OTHER․EXAMPLE" in output
    assert "&amp;amp;" not in output and "HTTPS://LINK.EXAMPLE" not in output
    assert ("https://docs.google.com/document/d/" + "synthetic_doc_with_underscores") in output


def test_large_finding_preserves_the_entire_quote_and_action(platform, state):
    model = sample_model(platform, state)
    citation = model.drift[0][0]["citations"][0] | {"quote": "&" * 1000, "end_char": 1005}
    summary, action = "&" * 500, "<" * 500
    model.drift = ([{"classification": "blocked", "summary": summary,
                    "recommended_action": action, "citations": [citation]}], [], 0)
    _, replies = digest.render_slack_blocks(model)
    blocks = replies[0]["blocks"]
    assert len(replies) == 1
    assert blocks[0]["text"]["text"].endswith("&amp;" * 500)
    assert blocks[1]["text"]["text"] == "*Next* · " + "&lt;" * 500
    assert blocks[2]["elements"][0] == {"type": "plain_text", "text": "“" + "&" * 1000 + "”"}
    metadata = blocks[2]["elements"][1]["text"]
    assert "chars 5–1005" in metadata and "d" * 64 in metadata
    assert "synthetic_doc_with_underscores" in metadata


def test_bot_safe_never_echoes_slack_errors_or_peer_payloads(platform, state, capsys, monkeypatch):
    drift_fixture(platform, state)
    channel = "C" + "A" * 8
    monkeypatch.setenv("DASH_ROADMAP_SLACK_CHANNEL_ID", channel)
    monkeypatch.setenv("DASH_ROADMAP_SLACK_BOT_TOKEN", "not-a-real-token")
    monkeypatch.setattr(slack, "http_post", lambda *args: json.dumps({
        "ok": False, "error": "sensitive_remote_text", "channel": channel,
        "message": {"text": "other sensitive text"},
    }).encode())
    root = str(state.team_root.parent.parent)
    assert cli.main(["digest", "--team", "platform", "--state-dir", root, "--post-slack", "--bot-safe"]) == 1
    output = capsys.readouterr()
    assert output.err == "" and json.loads(output.out) == {"ok": False, "error_code": "slack_error"}

def test_v2_validates_all_messages_then_reports_reply_failure(state, capsys, monkeypatch):
    from graph_fixture import (
        FOLDER,
        NOW,
        meetings,
        signal_finding,
        signal_snapshot,
    )
    from test_bot_safe import root
    from test_graph import build
    from test_signals import load

    from dash_roadmap import card, cli, slack

    graph = build(monkeypatch)
    snapshot = signal_snapshot(graph)
    state.write_json("roadmap-state.json", snapshot)
    load(state, graph, signal_finding(meetings(state)()))
    monkeypatch.setenv("DASH_ROADMAP_DRIVE_FOLDER_ID", FOLDER)
    monkeypatch.setenv("DASH_ROADMAP_SLACK_CHANNEL_ID", "C" * 9)
    monkeypatch.setenv(slack.ENV_TOKEN, "test-token")
    monkeypatch.setattr(cli, "clock", lambda: NOW)
    events = []
    original = card.validate_message

    def validate(payload, *, parent=False):
        events.append(("validate", parent))
        return original(payload, parent=parent)

    def send(payload, channel, token):
        thread = payload.get("thread_ts")
        events.append(("send", thread))
        if thread:
            raise slack.SlackError("Synthetic reply error")
        return {"ok": True, "ts": "1.2", "chars": len(payload["text"]), "channel_redacted": "C…"}

    monkeypatch.setattr(card, "validate_message", validate)
    monkeypatch.setattr(slack, "send_message", send)
    argv = ["digest", "--card", "v2", "--team", "platform", "--state-dir", root(state),
            "--include-drift", "--post-slack", "--bot-safe"]
    assert cli.main(argv) == 1
    out = capsys.readouterr()
    result = json.loads(out.out)
    assert not out.err and result["error_code"] == "slack_reply_failed"
    assert result["main_posted"] and result["evidence_attempted"] and not result["evidence_posted"]
    assert result["evidence_chunks_posted"] == 0 and not result["ok"]
    assert events[-2:] == [("send", None), ("send", "1.2")]
    assert ("validate", True) in events[:-2] and ("validate", False) in events[:-2]

    events.clear()
    with monkeypatch.context() as patch:
        patch.setattr(card, "pack_thread", lambda title, entries: [{"text": title, "blocks": []}] if entries else [])
        assert cli.main(argv) == 1
        assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": "invalid_data"}
        assert all(kind == "validate" for kind, _ in events)

    events.clear()
    snapshot.pop("graph")
    state.write_json("roadmap-state.json", snapshot)
    assert cli.main(argv) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False, "error_code": "invalid_data"}
    assert events == []
