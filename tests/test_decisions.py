import io
import json
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from dash_roadmap import decisions, register

ORIGIN = "https://decisions.services.dash.org"
SETTINGS = {"enabled": True, "base_url": ORIGIN}
TOKEN = {"DASH_ROADMAP_DECISIONS_TOKEN": "redacted-token"}


def fixture():
    return json.loads((Path(__file__).parent / "fixtures" / "decisions_http_wire.json").read_text())


class Response(io.BytesIO):
    status = 200
    headers = {}


def test_http_transport_pins_origin_and_encodes_cursor(monkeypatch):
    opener = Mock()
    opener.open.return_value = Response(b'{"items":[],"nextCursor":null}')
    build = Mock(return_value=opener)
    monkeypatch.setattr(decisions, "build_opener", build)
    client = decisions.DecisionsHttpClient(ORIGIN, TOKEN["DASH_ROADMAP_DECISIONS_TOKEN"], TOKEN)
    assert client.get("/api/v1/decisions", {"cursor": "a &x=#b"}, decisions.monotonic() + 30) == {
        "items": [], "nextCursor": None,
    }
    assert any(type(handler).__name__ == "RejectRedirects" for handler in build.call_args.args)
    request = opener.open.call_args.args[0]
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == "Bearer redacted-token"
    parsed = urlsplit(request.full_url)
    assert f"{parsed.scheme}://{parsed.netloc}" == ORIGIN
    assert parse_qs(parsed.query) == {"cursor": ["a &x=#b"]}


@pytest.mark.parametrize("view_change", [
    {"visibility": None}, {"visibility": "unknown"}, {"id": "L-3"}, {"id": "D-0001"},
    {"id": "D-12345678901"}, {"status": {}}, {"importance": {"overridden": {"level": "highest"}}},
    {"question": "\ud800"},
])
def test_malformed_decisions_fail_closed(view_change):
    view = fixture()["page"]["items"][1]
    view["decision"].update(view_change)
    with pytest.raises(decisions.InvalidResponse):
        decisions.parse_decision(view, ORIGIN)


@pytest.mark.parametrize("target", [
    {}, {"kind": None}, {"kind": False}, {"kind": ""}, {"kind": "   "},
    {"kind": "pullRequest", "repo": "dashpay/platform", "number": True},
    {"kind": "epic", "repo": "dashpay/platform", "number": 17, "release": "true"},
])
def test_malformed_blocking_targets_fail_closed(target):
    view = fixture()["page"]["items"][1]
    view["links"] = [{"direction": "blocks", "target": target}]
    with pytest.raises(decisions.InvalidResponse):
        decisions.parse_decision(view, ORIGIN)


@pytest.mark.parametrize("number", [False, 0, -1, 10**19, 10**100])
def test_issue_identity_rejects_out_of_range_numbers(number):
    with pytest.raises(decisions.InvalidResponse):
        decisions.issue_identity({"repo": "example-org/app", "number": number})


def test_issue_identity_accepts_nineteen_digits():
    assert decisions.issue_identity({"repo": "example-org/app", "number": 10**19 - 1}) == (
        "example-org/app", 10**19 - 1,
    )


@pytest.mark.parametrize("repo", ["dashpay/.", "dashpay/.."])
@pytest.mark.parametrize("use_target", [False, True])
def test_decisions_reject_dot_repository_names(repo, use_target):
    view = fixture()["page"]["items"][1]
    if use_target:
        view["links"] = [{"direction": "blocks", "target": {"kind": "pullRequest", "repo": repo, "number": 1}}]
    else:
        view["decision"]["project"] = repo
    with pytest.raises(decisions.InvalidResponse):
        decisions.parse_decision(view, ORIGIN)


def test_rejects_truncated_http_body_with_valid_json(monkeypatch):
    class Truncated(Response):
        headers = {"Content-Length": "999"}

    opener = Mock()
    opener.open.return_value = Truncated(b'{"items":[],"nextCursor":null}')
    monkeypatch.setattr(decisions, "build_opener", lambda *args: opener)
    client = decisions.DecisionsHttpClient(ORIGIN, TOKEN["DASH_ROADMAP_DECISIONS_TOKEN"], TOKEN)
    with pytest.raises(decisions.InvalidResponse):
        client.get("/api/v1/decisions", None, decisions.monotonic() + 30)


def test_response_bounds_and_register_pagination_cap(monkeypatch):
    monkeypatch.setattr(decisions, "MAX_RESPONSE_BYTES", 64)
    with pytest.raises(decisions.InvalidResponse):
        decisions.read_http_body(Response(b"x" * 80))
    monkeypatch.setattr(register, "MAX_PAGES", 2)
    get = Mock(side_effect=[{"items": [], "nextCursor": "one"}, {"items": [], "nextCursor": "two"}])
    monkeypatch.setattr(register.DecisionsHttpClient, "get", get)
    with pytest.raises(decisions.InvalidResponse):
        register.read_endpoint(Mock(get=get), "decisions", ORIGIN, float("inf"))
    assert get.call_count == 2


def test_effective_level_uses_computed_level_after_nullable_importance():
    view = fixture()["page"]["items"][1]
    view["decision"]["importance"] = {"level": None, "overridden": None}
    view["computedLevel"] = "medium"
    assert decisions.parse_decision(view, ORIGIN)["level"] == "medium"


@pytest.mark.parametrize("level", ["", False, 0])
def test_invalid_importance_level_does_not_fall_back_to_computed_level(level):
    view = fixture()["page"]["items"][1]
    view["decision"]["importance"] = {"level": level, "overridden": None}
    with pytest.raises(decisions.InvalidResponse):
        decisions.parse_decision(view, ORIGIN)
