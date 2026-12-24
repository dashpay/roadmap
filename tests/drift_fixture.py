"""Shared synthetic snapshot and drift report for transcript source tests."""

from graph_fixture import FOLDER, NOW, meetings, report, signal_finding, signal_snapshot
from test_graph import build

from dash_roadmap.drift import run_drift


def drift_fixture(state, monkeypatch):
    snapshot = signal_snapshot(build(monkeypatch))
    state.write_json("roadmap-state.json", snapshot)
    citation = meetings(state)()
    state.write_json("candidate.json", report(signal_finding(citation)))
    run_drift(snapshot, state, folder=FOLDER, input_report="candidate.json", now=NOW)
    return snapshot
