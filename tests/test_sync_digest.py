from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from graph_fixture import NOW, REPO, live, payloads
from test_cutover import hygiene_feed, sources

from dash_roadmap import sync
from dash_roadmap.graph import effective
from dash_roadmap.pr_hygiene import isoformat, read_snapshot, timestamp
from dash_roadmap.state_guard import UnsafeStatePathError
from dash_roadmap.sync import read_saved_snapshot


def test_read_saved_snapshot_treats_decode_errors_as_absent_and_propagates_unsafe_paths(state, monkeypatch):
    unsafe = UnsafeStatePathError("unsafe snapshot path")
    read_json = Mock(side_effect=[unsafe, ValueError("oversized decimal integer")])
    monkeypatch.setattr(state, "read_json", read_json)
    with pytest.raises(UnsafeStatePathError) as exc_info:
        read_saved_snapshot(state, "roadmap-state.json")
    assert exc_info.value is unsafe
    assert read_saved_snapshot(state, "roadmap-state.json") is None


def test_sync_does_not_pin_reader_time_before_github_finishes(state, monkeypatch):
    cfg, client, hygiene = sources(monkeypatch, count=1)
    reader = Mock(return_value=hygiene)
    sync.sync(cfg, state, client, hygiene_reader=reader)
    reader.assert_called_once_with(cfg.pr_hygiene, cfg.repos, now=None)


def test_sync_accepts_hygiene_published_while_github_was_being_read(state, monkeypatch):
    cfg, client, hygiene = sources(monkeypatch, count=1, data=payloads())

    def reader(*args, **kwargs):
        published = isoformat(datetime.now(UTC))
        hygiene.generated_at = published
        hygiene.endpoint_timestamps = dict.fromkeys(hygiene.endpoint_timestamps, published)
        hygiene.repo_data[REPO]["data_as_of"] = published
        return hygiene

    sync.sync(cfg, state, client, hygiene_reader=reader)

    graph = state.read_json(sync.SNAPSHOT)["graph"]
    assert effective(graph, timestamp(graph["generated_at"])[0])["coverage"]["hygiene"] is True


def test_sync_does_not_overwrite_a_sync_that_started_later(state, monkeypatch):
    cfg, client, hygiene = sources(monkeypatch, count=1, data=payloads())
    newer = SimpleNamespace(open_prs=lambda repo: [live(1), live(2)])

    def reader_overtaken_by_newer_sync(*args, **kwargs):
        sync.sync(cfg, state, newer, hygiene_reader=Mock(return_value=hygiene))
        return hygiene

    with pytest.raises(sync.StaleSyncWriteError):
        sync.sync(cfg, state, client, hygiene_reader=reader_overtaken_by_newer_sync)

    assert state.read_json(sync.SNAPSHOT)["totals"]["open_prs"] == 2


def test_sync_applies_the_hygiene_age_limit_when_the_snapshot_is_stamped(state, monkeypatch):
    cfg, client, _ = sources(monkeypatch, count=3, data=payloads())
    cfg.pr_hygiene["base_url"] = "https://example.com"

    def reader_just_inside_the_limit(settings, repos, **kwargs):
        read_at = datetime.now(UTC)
        published = isoformat(read_at - timedelta(hours=settings["max_snapshot_age_hours"]))
        return read_snapshot(settings, repos, fetch=hygiene_feed(published), now=read_at)

    result = sync.sync(cfg, state, client, hygiene_reader=reader_just_inside_the_limit)

    assert (result["status"], result["pr_hygiene_code"], result["unknown_prs"]) == ("partial", "expired", 3)
    saved = state.read_json(sync.SNAPSHOT)
    assert saved["pr_hygiene"]["available"] is False
    assert saved["graph"]["coverage"]["hygiene"] is False


def test_sync_classifies_milestone_when_release_omits_branches(state, monkeypatch):
    cfg, client, hygiene = sources(monkeypatch, count=2, data=payloads())
    cfg.releases[cfg.active_release].pop("branches")
    client.open_prs = lambda repo: [live(1, milestone="v5.2.0"), live(2)]
    result = sync.sync(cfg, state, client, now=NOW, hygiene_reader=Mock(return_value=hygiene))
    assert result["status"] == "complete" and result["release_prs"] == 1
    graph = state.read_json(sync.SNAPSHOT)["graph"]
    assert [pr["number"] for pr in graph["prs"].values() if pr["in_release"]] == [1]


def test_sync_refuses_to_replace_equal_or_newer_snapshot(state, monkeypatch):
    cfg, client, hygiene = sources(monkeypatch, count=1, data=payloads())
    reader = Mock(return_value=hygiene)
    sync.sync(cfg, state, client, now=NOW, hygiene_reader=reader)
    archive_path = f"graph-history/{NOW.date()}.json"
    before = state.read_bytes(sync.SNAPSHOT), state.read_bytes(archive_path)
    for when in (NOW, NOW - timedelta(seconds=1)):
        with pytest.raises(sync.StaleSyncWriteError):
            sync.sync(cfg, state, client, now=when, hygiene_reader=reader)
        assert (state.read_bytes(sync.SNAPSHOT), state.read_bytes(archive_path)) == before




@pytest.mark.parametrize("method", ["read_json", "list_dir"])
@pytest.mark.parametrize("error", [OSError, UnsafeStatePathError])
def test_transient_graph_history_read_preserves_todays_entry(monkeypatch, state, method, error):
    from graph_fixture import NOW as GRAPH_NOW
    from graph_fixture import decision, epic, payloads
    from test_graph import run_sync

    healthy = payloads(epics=[epic(111, holds=["D-1"])], decisions=[decision(1)])
    run_sync(monkeypatch, state, healthy, GRAPH_NOW - timedelta(days=1))
    run_sync(monkeypatch, state, healthy, GRAPH_NOW)
    path = f"graph-history/{GRAPH_NOW.date()}.json"
    before = state.read_bytes(path)
    original = getattr(state, method)
    failing_target = path if method == "read_json" else "graph-history"

    def fail_once(target):
        if target == failing_target:
            monkeypatch.setattr(state, method, original)
            raise error("Synthetic transient read error")
        return original(target)

    monkeypatch.setattr(state, method, fail_once)
    failed = payloads()
    failed["roadmap"] = {}
    result, _ = run_sync(monkeypatch, state, failed, GRAPH_NOW + timedelta(hours=1))
    assert result["warnings"].count("graph_history_failed") == 1
    assert state.read_bytes(path) == before
    assert state.read_json(path)["days"]["values"] == {"decide:D-1": 2}
    run_sync(monkeypatch, state, healthy, GRAPH_NOW + timedelta(days=1))
    assert state.read_json("roadmap-state.json")["graph"]["action_days"] == {"decide:D-1": 3}


def test_roadmap_outage_on_new_day_preserves_last_success_without_archiving_it(monkeypatch, state):
    from graph_fixture import NOW as GRAPH_NOW
    from graph_fixture import STAMP, payloads
    from test_graph import run_sync

    run_sync(monkeypatch, state, payloads(), GRAPH_NOW)
    failed = payloads()
    failed["roadmap"] = {}
    tomorrow = GRAPH_NOW + timedelta(days=1)
    run_sync(monkeypatch, state, failed, tomorrow)
    assert "last_ok_at" not in state.read_json(f"graph-history/{tomorrow.date()}.json")
    assert state.read_json("roadmap-state.json")["graph"]["register"]["last_ok_at"] == STAMP
