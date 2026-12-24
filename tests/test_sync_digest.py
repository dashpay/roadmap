from datetime import timedelta
from unittest.mock import Mock

import pytest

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
