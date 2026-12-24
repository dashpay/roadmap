import json
from io import BytesIO
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from dash_roadmap import slack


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


def test_slack_http_post_rejects_redirects_with_timeout(monkeypatch):
    response = BytesIO()
    opener = Mock()
    opener.open.side_effect = HTTPError(slack.API, 302, "Found", {}, response)
    build = Mock(return_value=opener)
    monkeypatch.setattr(slack, "build_opener", build)

    with pytest.raises(slack.SlackError, match="HTTP error 302"):
        slack.http_post(slack.API, {}, b"{}", 100)

    [handler] = build.call_args.args
    assert isinstance(handler, slack.RejectRedirects)
    assert opener.open.call_count == 1
    [request] = opener.open.call_args.args
    assert request.get_method() == "POST" and request.full_url == slack.API
    assert opener.open.call_args.kwargs == {"timeout": 20}
    assert handler.redirect_request(request, response, 302, "Found", {}, "https://example.invalid") is None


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
    argv = ["digest", "--team", "platform", "--state-dir", root(state),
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
