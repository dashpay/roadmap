import json
from copy import deepcopy
from datetime import timedelta
from io import BytesIO

import pytest
from graph_fixture import NOW, payloads
from test_config_state import change, team_files  # noqa: F401
from test_cutover import invoke, result, sources

from dash_roadmap import qa
from dash_roadmap.config import ConfigError, load_team
from dash_roadmap.pr_hygiene import isoformat

SETTINGS = {"url": "https://example.com/qa-summary.json", "max_age_hours": 24}
COUNT_KEYS = ("cases", "recorded", "pass", "fail", "blocked", "skipped")
LINE = ("QA 5.2 · 1518/1899 recorded · 1472 pass · 10 fail · 17 blocked · 19 skipped"
        " · dev.2: 91 pass of 101 recorded")


def counts(*values):
    return dict(zip(COUNT_KEYS, values, strict=True))


def scope(first, second):
    return {"totals": {key: first[key] + second[key] for key in COUNT_KEYS}, "by_app": {"4": first, "5": second}}


def summary(age=timedelta(hours=1)):
    return {
        "schema_version": 1,
        "generated_at": isoformat(NOW - age),
        "network": "testnet",
        "contract_id": "AphL1AdPUawPomBtZyQieQ88jnWMTYBXyW9MibmZ5XXp",
        "release": "5.2",
        "newest_prerelease": {"tag": "v5.2.0-dev.2", "commit": "b004fbe594"},
        "family_latest": scope(counts(1000, 900, 880, 8, 6, 6), counts(899, 618, 592, 2, 11, 13)),
        "newest_prerelease_only": scope(counts(1000, 100, 90, 1, 1, 8), counts(899, 1, 1, 0, 0, 0)),
    }


def line(payload, now=NOW):
    return qa.qa_line(qa.read_qa(SETTINGS, "5.2", fetch=lambda url: payload), "5.2", 24, now)


def test_summary_is_reduced_to_totals_and_the_prerelease_tag():
    seen = []
    value = qa.read_qa(SETTINGS, "5.2", fetch=lambda url: seen.append(url) or summary())
    assert seen == [SETTINGS["url"]]
    assert value == {
        "code": None, "release": "5.2", "generated_at": summary()["generated_at"],
        "totals": counts(1899, 1518, 1472, 10, 17, 19),
        "prerelease": "v5.2.0-dev.2", "prerelease_totals": counts(1899, 101, 91, 1, 1, 8),
    }
    assert line(summary()) == LINE


def test_prerelease_without_results_or_without_a_tag():
    untested = summary()
    untested["newest_prerelease"] = {"tag": "v5.2.0-dev.3", "commit": None}
    untested["newest_prerelease_only"] = scope(counts(1000, 0, 0, 0, 0, 0), counts(899, 0, 0, 0, 0, 0))
    assert line(untested).endswith(" · dev.3: no results yet")
    untagged = summary() | {"newest_prerelease": None}
    assert line(untagged).endswith(" · 19 skipped")


@pytest.mark.parametrize("edit", [
    lambda s: s.update(notes="text from the chain"),
    lambda s: s.pop("contract_id"),
    lambda s: s.update(schema_version=2),
    lambda s: s.update(schema_version=True),
    lambda s: s.update(network="devnet"),
    lambda s: s.update(contract_id="not a contract"),
    lambda s: s.update(generated_at="yesterday"),
    lambda s: s.update(release="5.2 <!channel>"),
    lambda s: s.update(newest_prerelease={"tag": "v5.2.0-<!channel>", "commit": None}),
    lambda s: s.update(newest_prerelease={"tag": "v5.3.0-dev.1", "commit": None}),
    lambda s: s.update(newest_prerelease={"tag": "v5.2.0-dev.2", "commit": "main"}),
    lambda s: s["family_latest"]["totals"].update(title="text from the chain"),
    lambda s: s["family_latest"]["totals"].update(recorded="1518"),
    lambda s: s["family_latest"]["by_app"]["4"].update({"pass": 879, "fail": 9, "cases": True}),
    lambda s: s["family_latest"]["by_app"]["4"].update(fail=-8, skipped=22),
    lambda s: s["family_latest"]["by_app"].update({"wallet": counts(0, 0, 0, 0, 0, 0)}),
    lambda s: s["family_latest"].update(totals=counts(1899, 1518, 1473, 9, 17, 19)),
    lambda s: s["newest_prerelease_only"].update(totals=counts(1899, 102, 91, 1, 1, 8)),
    lambda s: s["newest_prerelease_only"]["by_app"]["5"].update(cases=0),
    lambda s: s.update(family_latest=[]),
])
def test_rejects_anything_but_the_contract(edit):
    payload = deepcopy(summary())
    edit(payload)
    assert qa.read_qa(SETTINGS, "5.2", fetch=lambda url: payload) == {"code": "invalid"}


def test_unreadable_source_and_another_release():
    def outage(url):
        raise OSError("Synthetic outage")

    assert qa.read_qa(SETTINGS, "5.2", fetch=outage) == {"code": "unavailable"}
    moved = summary() | {"release": "5.3", "newest_prerelease": None}
    assert qa.read_qa(SETTINGS, "5.2", fetch=lambda url: moved) == {"code": "wrong_release"}


@pytest.mark.parametrize("value", [None, {}, {"code": "invalid"}, {"code": None, "release": "5.2"}, "text"])
def test_missing_or_broken_saved_value_is_unavailable(value):
    assert qa.qa_line(value, "5.2", 24, NOW) == "QA data unavailable"


def test_age_limit_is_judged_when_the_line_is_shown():
    assert line(summary(timedelta(hours=24))).startswith("QA 5.2 · ")
    assert line(summary(timedelta(hours=24, seconds=1))) == "QA data unavailable"
    assert line(summary(timedelta(seconds=-60))) == "QA data unavailable"
    assert line(summary(), NOW + timedelta(days=1)) == "QA data unavailable"


@pytest.mark.parametrize("body,accepted", [(b'{"a": 1}', True), (b" " * 65536 + b"{}", False)])
def test_fetch_is_bounded_and_refuses_redirects(monkeypatch, body, accepted):
    class Response(BytesIO):
        status = 200

    handlers = []

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == SETTINGS["url"] and timeout == 15
            return Response(body)

    monkeypatch.setattr(qa, "build_opener", lambda *args: handlers.extend(args) or Opener())
    if accepted:
        assert REAL_FETCH(SETTINGS["url"]) == {"a": 1}
    else:
        with pytest.raises(ValueError):
            REAL_FETCH(SETTINGS["url"])
    assert [type(handler).__name__ for handler in handlers] == ["RejectRedirects"]


REAL_FETCH = qa.fetch_summary


def test_platform_release_reads_the_dashboard_summary(platform):
    assert platform.releases["5.2"]["qa"] == {
        "url": "https://dashpay.github.io/qa-dashboard-site/qa-summary.json", "max_age_hours": 24}


@pytest.mark.parametrize("block", [
    {"url": "http://example.com/qa.json", "max_age_hours": 24},
    {"url": "https://example.com/qa.json"},
    {"url": "https://example.com/qa.json", "max_age_hours": 0},
    {"url": "https://example.com/qa.json", "max_age_hours": 24, "apps": [4]},
])
def test_invalid_qa_block(team_files, block):  # noqa: F811
    root, directory = team_files
    change(directory / "releases.yml", lambda data: data["releases"][0].update(qa=block))
    with pytest.raises(ConfigError):
        load_team("platform", root)


def card_head(state, capsys):
    preview = state.team_root.parent.parent
    assert invoke(state, "digest", "--slack-blocks-file", "blocks.json") in (0, None)
    capsys.readouterr()
    blocks = json.loads((preview / "teams/platform/blocks.json").read_text())["parent"]["blocks"]
    return blocks[0]["text"]["text"]


@pytest.mark.parametrize("payload,expected", [(summary(), LINE), (None, "QA data unavailable")])
def test_qa_never_changes_sync_or_verdict(state, monkeypatch, capsys, payload, expected):
    cfg, _, _ = sources(monkeypatch, count=3, data=payloads())
    without = result(state, capsys, "sync")
    head_without = card_head(state, capsys)
    assert "QA" not in head_without

    def fetch(url):
        if payload is None:
            raise OSError("Synthetic outage")
        return payload

    monkeypatch.setattr(qa, "fetch_summary", fetch)
    cfg.releases["5.2"]["qa"] = dict(SETTINGS)
    other = type(state)(state.team_root.parents[2] / "with-qa", "platform")

    assert result(other, capsys, "sync") == without
    assert card_head(other, capsys) == f"{head_without}\n{expected}"
