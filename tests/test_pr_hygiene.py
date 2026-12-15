
from datetime import UTC, datetime
from urllib.error import HTTPError

import pytest

from dash_roadmap.pr_hygiene import RejectRedirects, fetch_endpoint, read_snapshot

NOW = datetime(2026, 12, 15, 10, tzinfo=UTC)
FRESH = "2026-12-15T09:00:00.000000001Z"
EXPIRED = "2026-12-15T06:59:59Z"


def make_feed(config):
    return {
        "repos": {"generated_at": FRESH, "repos": [
            {"repo": name, "data_as_of": FRESH, "stale": False, "slot_limit": 5} for name in config.repos
        ]},
        "prs": {"generated_at": FRESH, "prs": [], "stale_repos": []},
        "people": {"generated_at": FRESH, "people": [], "stale_repos": []},
    }


def read(config, payload):
    return read_snapshot(config.pr_hygiene, config.repos, now=NOW, fetch=lambda _, endpoint: payload[endpoint])


@pytest.mark.parametrize("name", ["prs", "repos", "people"])
def test_age_applies_to_all_three_endpoints(platform, name):
    feed = make_feed(platform)
    feed[name]["generated_at"] = EXPIRED
    snapshot = read(platform, feed)
    assert not snapshot.available
    assert snapshot.endpoint_timestamps[name] == EXPIRED
    assert "outside the allowed age" in snapshot.error


@pytest.mark.parametrize("stamp", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"])
def test_out_of_range_utc_timestamp_invalidates_snapshot(platform, stamp):
    feed = make_feed(platform)
    feed["people"]["generated_at"] = stamp
    snapshot = read(platform, feed)
    assert not snapshot.available and snapshot.error == "/people: ValueError"


def test_rejects_per_repo_old_data_even_when_stale_false(platform):
    feed = make_feed(platform)
    feed["repos"]["repos"][0]["data_as_of"] = EXPIRED
    snapshot = read(platform, feed)
    assert "dashpay/platform" in snapshot.expired_repos
    assert snapshot.stale_repos == set()
    assert snapshot.available and not snapshot.mixed_snapshots
    assert not snapshot.repo_available("dashpay/platform")
    assert snapshot.repo_available("dashpay/tenderdash")


@pytest.mark.parametrize("loc", ["repos", "prs"])
def test_detects_even_submicrosecond_difference_across_repos_and_endpoints(platform, loc):
    feed = make_feed(platform)
    other = "2026-12-15T09:00:00.000000002Z"
    if loc == "repos":
        feed["repos"]["repos"][0]["data_as_of"] = other
    else:
        feed["prs"]["generated_at"] = other
    snapshot = read(platform, feed)
    assert snapshot.mixed_snapshots and not snapshot.available


def test_stale_repo_and_absent_pr_are_not_clean(platform):
    feed = make_feed(platform)
    feed["people"]["stale_repos"] = ["Dashpay/Platform"]
    feed["repos"]["repos"][0]["data_as_of"] = "2026-12-15T08:45:00Z"
    snapshot = read(platform, feed)
    assert snapshot.available and not snapshot.mixed_snapshots
    assert snapshot.lookup(("dashpay/platform", 1)) == (None, "pr_hygiene_unavailable")
    assert snapshot.lookup(("dashpay/tenderdash", 1)) == (None, "missing_from_pr_hygiene")


def test_network_failure_does_not_skip_other_endpoint_timestamps(platform):
    feed = make_feed(platform)

    def fetch(_, name):
        if name == "people":
            raise TimeoutError
        return feed[name]

    snapshot = read_snapshot(platform.pr_hygiene, platform.repos, now=NOW, fetch=fetch)
    assert snapshot.endpoint_timestamps == {"repos": FRESH, "prs": FRESH, "people": None}
    assert not snapshot.available and "/people" in snapshot.error


def test_readonly_http_no_redirect_no_auth_timeout(monkeypatch):
    class Redirect:
        def open(self, request, timeout):
            assert timeout == 15
            assert request.get_method() == "GET"
            assert request.full_url == "https://hygiene.example/api/v1/repos"
            assert request.get_header("Authorization") is None
            raise HTTPError(request.full_url, 302, "found", {}, None)

    def opener(handler):
        assert isinstance(handler, RejectRedirects)
        assert handler.redirect_request(None, None, 302, "", {}, "https://elsewhere.invalid") is None
        return Redirect()

    monkeypatch.setattr("dash_roadmap.pr_hygiene.build_opener", opener)
    with pytest.raises(HTTPError, match="302"):
        fetch_endpoint("https://hygiene.example", "repos")
