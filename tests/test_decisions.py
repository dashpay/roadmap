import io
import json
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from dash_roadmap import decisions

ORIGIN = "https://decisions.services.dash.org"
SETTINGS = {"enabled": True, "base_url": ORIGIN, "provider": "http"}
TOKEN = {"DASH_ROADMAP_DECISIONS_TOKEN": "redacted-token"}


def fixture(name):
    return json.loads((Path(__file__).parent / "fixtures" / f"decisions_{name}_wire.json").read_text())



class Response(io.BytesIO):
    status = 200
    headers = {}


def serve(monkeypatch, *pages):
    def respond(request, *, timeout):
        page = next(queue)
        if isinstance(page, Exception):
            raise page
        return Response(json.dumps(page).encode())

    queue = iter(pages)
    opener = Mock()
    opener.open.side_effect = respond
    build = Mock(return_value=opener)
    monkeypatch.setattr(decisions, "build_opener", build)
    return build, opener.open


def test_http_contract_and_scope(monkeypatch, platform):
    wire = fixture("http")
    build, request = serve(monkeypatch, {"items": [], "nextCursor": "a &x=#b"}, wire["page"], wire["roadmap"])
    result = decisions.read_decisions(SETTINGS, environ=TOKEN)
    assert result["available"] and result["anchors_available"]
    assert any(type(handler).__name__ == "RejectRedirects" for handler in build.call_args.args)
    calls = [call.args[0] for call in request.call_args_list]
    assert [row.get_method() for row in calls] == ["GET"] * 3
    assert all(row.get_header("Authorization") == "Bearer redacted-token" for row in calls)
    assert parse_qs(urlsplit(calls[1].full_url).query) == {
        "cursor": ["a &x=#b"], "status": ["needsYou,grading"], "limit": ["100"],
    }
    assert calls[2].full_url == ORIGIN + "/api/v1/roadmap"
    epics = [{"key": "5.2/pq-dashpay", "issue_number": 17, "gate": platform.active_gates[0],
              "status": "In Progress", "release": "5.2", "linked_prs": []}]
    result = decisions.scope_decisions(result, platform, epics, {"dashpay/platform#100"})
    assert [row["id"] for row in result["items"]] == ["D-3", "D-12", "D-2", "D-8"]
    assert result["open_count"] == 4 and result["other_scoped_open_count"] == 1
    assert result["active_blocking_count"] == 3
    assert result["items"][0]["epic_keys"] == ["5.2/pq-dashpay"]
    assert result["items"][1]["frees_prs"] == 2 and "Private rationale" not in str(result)
    assert result["items"][2]["level"] == "high"
    zero = decisions.scope_decisions(decisions.read_decisions(
        SETTINGS | {"enabled": False}, environ=TOKEN) | {"items": [result["items"][-1]]},
        platform, [], set())
    assert zero["active_blocking_count"] == 0 and zero["other_scoped_open_count"] == 1


@pytest.mark.parametrize("change", [
    {"visibility": None}, {"visibility": "unknown"}, {"id": "L-3"}, {"id": "D-0001"},
    {"id": "D-12345678901"}, {"status": {}}, {"importance": {"overridden": {"level": "highest"}}},
])
def test_invalid_record_discards_earlier_pages(monkeypatch, change):
    good = fixture("http")["page"]["items"][1]
    bad = {"decision": good["decision"] | change}
    serve(monkeypatch, {"items": [good], "nextCursor": "cursor"}, {"items": [bad], "nextCursor": None})
    result = decisions.read_decisions(SETTINGS, environ=TOKEN)
    assert (result["available"], result["error"], result["items"]) == (False, "decisions_invalid_response", [])


@pytest.mark.parametrize("page", [{"items": []}, {"decisions": [], "nextCursor": None},
                                   {"items": [], "nextCursor": ""}, {"items": [], "nextCursor": "one"}])
def test_invalid_page_or_repeated_cursor(monkeypatch, page):
    serve(monkeypatch, {"items": [], "nextCursor": "one"}, page)
    assert decisions.read_decisions(SETTINGS, environ=TOKEN)["error"] == "decisions_invalid_response"


def test_missing_visibility_and_unavailable_anchors(monkeypatch):
    wire = fixture("http")
    bad = wire["page"]["items"][1]
    del bad["decision"]["visibility"]
    serve(monkeypatch, {"items": [bad], "nextCursor": None})
    assert decisions.read_decisions(SETTINGS, environ=TOKEN)["error"] == "decisions_invalid_response"
    serve(monkeypatch, {"items": [], "nextCursor": None}, OSError("remote sentinel"))
    result = decisions.read_decisions(SETTINGS, environ=TOKEN)
    assert result["available"] and not result["anchors_available"] and "remote sentinel" not in str(result)


def test_disabled_unconfigured_and_untrusted_do_no_io(monkeypatch):
    build, request = serve(monkeypatch)
    run = Mock(side_effect=AssertionError("subprocess forbidden"))
    monkeypatch.setattr(decisions, "run_cli", run)
    for settings, env, error in [
        ({}, TOKEN, "decisions_disabled"),
        (SETTINGS, {}, "decisions_unconfigured"),
        (SETTINGS, TOKEN | {"DASH_ROADMAP_DECISIONS_TOKEN": "bad\ntoken"}, "decisions_unconfigured"),
        (SETTINGS | {"base_url": "https://unknown.invalid"}, TOKEN, "decisions_untrusted_origin"),
        (SETTINGS | {"provider": "isolated_cli"}, TOKEN, "decisions_unconfigured"),
    ]:
        assert decisions.read_decisions(settings, environ=env)["error"] == error
    build.assert_not_called()
    request.assert_not_called()
    run.assert_not_called()


def test_cli_requires_isolated_home_and_scrubs_environment(monkeypatch, tmp_path):
    home = tmp_path / "user"
    home.mkdir()
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    run = Mock(side_effect=[fixture("cli"), fixture("http")["roadmap"]])
    monkeypatch.setattr(decisions, "run_cli", run)
    monkeypatch.setattr(decisions, "which", lambda *args, **kwargs: "/opt/isolated/bin/decide")
    settings = SETTINGS | {"provider": "isolated_cli"}
    env = TOKEN | {"HOME": str(home), "PATH": "/bin", "DECISIONS_HOME": str(home / "personal"),
                   "DASH_ROADMAP_DECISIONS_ISOLATED_HOME": str(isolated)}
    for alt in (home, home / "personal", isolated / ".." / "user"):
        assert not decisions.read_decisions(settings, environ=env | {
            "DASH_ROADMAP_DECISIONS_ISOLATED_HOME": str(alt)})["available"]
    outbox = isolated / "outbox"
    outbox.mkdir()
    (outbox / "queued").touch()
    assert not decisions.read_decisions(settings, environ=env)["available"]
    run.assert_not_called()
    (outbox / "queued").unlink()
    outbox.rmdir()
    assert decisions.read_decisions(settings, environ=env)["available"]
    assert [call.args[0][1:] for call in run.call_args_list] == [
        ["--home", str(isolated), "list", "--status", "needsYou,grading", "--limit", "100", "--json"],
        ["--home", str(isolated), "epic", "list", "--json"],
    ]
    assert all(call.kwargs["env"] == {"PATH": "/bin", "HOME": str(home)} for call in run.call_args_list)


def test_rejects_truncated_http_body_with_valid_json(monkeypatch):
    class Truncated(Response):
        headers = {"Content-Length": "999"}

    opener = Mock()
    opener.open.return_value = Truncated(b'{"items":[],"nextCursor":null}')
    monkeypatch.setattr(decisions, "build_opener", lambda *args: opener)
    result = decisions.read_decisions(SETTINGS, environ=TOKEN)
    assert not result["available"] and result["error"] == "decisions_invalid_response"
    assert opener.open.call_count == 1


def test_oversize_and_incomplete_pagination_fail_closed(monkeypatch):
    monkeypatch.setattr(decisions, "MAX_RESPONSE_BYTES", 64)
    _, request = serve(monkeypatch, {"items": [], "nextCursor": "x" * 80})
    assert decisions.read_decisions(SETTINGS, environ=TOKEN)["error"] == "decisions_invalid_response"
    assert request.call_count == 1
    monkeypatch.setattr(decisions, "MAX_PAGES", 2)
    _, request = serve(monkeypatch, {"items": [], "nextCursor": "one"}, {"items": [], "nextCursor": "two"})
    assert decisions.read_decisions(SETTINGS, environ=TOKEN)["error"] == "decisions_invalid_response"
    assert request.call_count == 2


def test_total_deadline_caps_the_anchor_request(monkeypatch):
    from threading import Event
    from time import monotonic

    release = Event()
    opener = Mock()

    def respond(request, *, timeout):
        if request.full_url.endswith("/roadmap"):
            release.wait(3)
        return Response(b'{"items":[],"nextCursor":null}')

    opener.open.side_effect = respond
    monkeypatch.setattr(decisions, "build_opener", lambda *args: opener)
    monkeypatch.setattr(decisions, "TOTAL_TIMEOUT", 0.2)
    start = monotonic()
    try:
        result = decisions.read_decisions(SETTINGS, environ=TOKEN)
    finally:
        release.set()
    assert monotonic() - start < 2
    assert result["available"] and not result["anchors_available"]
    assert 0 < opener.open.call_args.kwargs["timeout"] <= 0.2


def test_cli_never_launches_personal_cargo_binary(monkeypatch, tmp_path):
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    monkeypatch.setattr(decisions, "which", lambda *args, **kwargs: str(tmp_path / ".cargo/bin/decide"))
    launch = Mock(side_effect=AssertionError("Personal CLI invoked"))
    monkeypatch.setattr(decisions, "run_cli", launch)
    result = decisions.read_decisions(
        SETTINGS | {"provider": "isolated_cli"},
        environ={"HOME": str(tmp_path), "DASH_ROADMAP_DECISIONS_ISOLATED_HOME": str(isolated)},
    )
    assert result["error"] == "decisions_unavailable"
    launch.assert_not_called()


def test_non_utf8_metadata_fails_closed(monkeypatch):
    page = fixture("http")["page"]
    page["items"][0]["decision"]["question"] = "\ud800"
    serve(monkeypatch, page)
    assert decisions.read_decisions(SETTINGS, environ=TOKEN)["error"] == "decisions_invalid_response"


def test_effective_level_falls_back_to_computed_level_after_nullable_importance(monkeypatch):
    wire = fixture("http")
    view = wire["page"]["items"][1]
    view["decision"]["importance"] = {"level": None, "overridden": None}
    view["computedLevel"] = "medium"
    serve(monkeypatch, wire["page"], wire["roadmap"])
    result = decisions.read_decisions(SETTINGS, environ=TOKEN)
    assert result["items"][1]["level"] == "medium"
