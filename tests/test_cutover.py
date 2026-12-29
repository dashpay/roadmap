import ast
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from graph_fixture import (
    NOW,
    REPO,
    STAMP,
    decision,
    epic,
    item,
    key,
    live,
    payloads,
    signal_snapshot,
    world,
)
from test_graph import build
from test_register import read

from dash_roadmap import cli, slack, sync
from dash_roadmap.dev_workflow import load_snapshot, render_show
from dash_roadmap.github_client import GitHubClient, IncompleteReadError
from dash_roadmap.local_config import load_local
from dash_roadmap.pr_hygiene import isoformat, read_snapshot
from dash_roadmap.slack import SlackError

ROOT = Path(__file__).resolve().parents[1]
DUPLICATE = (1, {"ok": False, "error_code": "delivery_already_attempted"})
SYNC_KEYS = set("""ok team status open_prs unknown_prs github_read_errors register_available
    graph_epics graph_prs graph_linked_prs gates_overdue actions_p0 actions_p1 actions_p2
    release_prs pr_hygiene_code pr_hygiene_age_minutes""".split())
CARD_KEYS = set("""ok team card status verdict gates_overdue epics_open actions_p0 actions_p1 actions_p2
    signals signals_rejected warnings_count""".split())


def invoke(state, command, *args):
    return cli.main([command, "--team", "platform", "--state-dir", str(state.team_root.parent.parent), *args])


def hygiene_feed(published):
    def fetch(_, endpoint):
        if published is None:
            raise OSError("Synthetic outage")
        rows = {
            "repos": [{"repo": REPO, "stale": False, "data_as_of": published}],
            "prs": [{"key": f"{REPO}#{n}", "repo": REPO, "number": n, "stage": "review",
                     "objectors": [], "blockers": [], "asks": []} for n in (1, 2, 3)],
            "people": [],
        }
        return {"generated_at": published, endpoint: rows[endpoint], "stale_repos": []}

    return fetch


def result(state, capsys, command, *args):
    code = invoke(state, command, "--bot-safe", *args)
    captured = capsys.readouterr()
    assert not captured.err
    return code, json.loads(captured.out)


def test_retired_surfaces():
    assert not (ROOT / "src/dash_roadmap/bootstrap.py").exists()
    pattern = re.compile(r"Project #3|\bbootstrap\b|\blink-pr\b|\bmove\b|pr_overrides|Roadmap:")
    paths = [ROOT / "README.md"]
    paths.extend(path for directory in ("src", "teams", "docs", "skills")
                 for path in (ROOT / directory).rglob("*") if path.suffix in {".py", ".md", ".yml"})
    for path in paths:
        for line in path.read_text().splitlines():
            if path.name == "SPEC.md" and "retired" in line:
                continue
            assert not pattern.search(line.replace('"bootstrap.lock"', "")), (path, line)
    digest = cli.parser()._subparsers._group_actions[0].choices["digest"]
    assert {"--card", "--out-file", "--format", "--card-file", "--evidence-file", "--post-orca-slack",
            "--orca-target"}.isdisjoint(digest._option_string_actions)


@pytest.mark.parametrize("attempt", [
    lambda c: c.get("/user", method="PATCH"),
    lambda c: c.get("/user", body={}),
    lambda c: c.get("https://example.com/user"),
    lambda c: c.get("//example.com/user"),
    lambda c: c._read("/user", query="{ viewer { login } }", variables={}),
    lambda c: c._read("https://example.com/graphql", query="{ viewer { login } }", variables={}),
    lambda c: c.graphql("mutation { write }"),
    lambda c: c.graphql("subscription { stream }"),
    lambda c: c.graphql("query { viewer { login } } mutation { write }"),
])
def test_rejected_github_requests_start_no_process(monkeypatch, attempt):
    monkeypatch.setattr("dash_roadmap.github_client.subprocess.run", lambda *a, **k: pytest.fail("process started"))
    with pytest.raises((TypeError, IncompleteReadError)):
        attempt(GitHubClient())


def test_closing_issue_pagination():
    def page(nodes, more=False):
        return {"nodes": nodes, "pageInfo": {"hasNextPage": more, "endCursor": "next" if more else None}}

    pr = live(1) | {"closingIssuesReferences": page([{"id": "a"}], True) | {"totalCount": 2}}
    client = GitHubClient()
    calls = []

    def graphql(query, **variables):
        calls.append(variables["cursor"])
        if variables["cursor"] is None:
            return {"repository": {"pullRequests": page([pr])}}
        return {"node": {"closingIssuesReferences": page([{"id": "b"}]) | {"totalCount": 2}}}

    client.graphql = graphql
    assert client.open_prs(REPO)[0]["closing_issues"] == [{"id": "a"}, {"id": "b"}]
    assert calls == [None, "next"]


def sources(monkeypatch, *, data=None, count=0, missing=0, failed=False, max_abs=10, max_pct=10, extra_failed=False):
    cfg, default_data, _, feed = world()
    cfg.decisions["enabled"] = True
    cfg.pr_hygiene.update(max_missing_prs_abs=max_abs, max_missing_prs_pct=max_pct, dashboard_url="https://example.com")
    if extra_failed:
        cfg.repos["example-org/failed"] = {}
        feed.repo_data["example-org/failed"] = {"data_as_of": STAMP}
    register, _ = read(monkeypatch, default_data if data is None else data)
    monkeypatch.setattr(sync, "read_register", lambda *a, **k: register)
    feed.prs = {(REPO, number): {} for number in range(missing + 1, count + 1)}

    def open_prs(repo):
        if failed or repo != REPO:
            def incomplete():
                yield live(1) | {"repository": {"nameWithOwner": repo}}
                raise IncompleteReadError("Synthetic failure")

            return incomplete()
        return [live(i) for i in range(1, count + 1)]

    client = SimpleNamespace(open_prs=open_prs, get=lambda _: {"login": "dev-b"})
    monkeypatch.setattr(cli, "GitHubClient", lambda: client)
    monkeypatch.setattr(cli, "load_team", lambda *a: cfg)
    monkeypatch.setattr(cli, "sync", lambda config, guard, github: sync.sync(
        config, guard, github, now=NOW, hygiene_reader=lambda *a, **k: feed))
    return cfg, client, feed


@pytest.mark.parametrize("count,missing,max_abs,max_pct,failed,extra_failed,exceeded,exit_code", [
    (185, 1, 10, 10, False, False, False, 0),
    (185, 11, 10, 10, False, False, True, 3),
    (19, 2, 10, 10, False, False, True, 3),
    (100, 10, 10, 10, False, True, False, 3),
    (0, 0, 10, 10, True, False, False, 3),
    (0, 0, 10, 10, False, False, False, 0),
])
def test_missing_threshold(state, monkeypatch, capsys, count, missing, max_abs, max_pct, failed, extra_failed,
                           exceeded, exit_code):
    outside = item(1, "pullRequest")
    outside["item"]["repo"] = "other-org/app"
    sources(monkeypatch, data=payloads(epics=[epic(101, items=[outside])]), count=count, missing=missing,
            failed=failed, extra_failed=extra_failed, max_abs=max_abs, max_pct=max_pct)
    code, output = result(state, capsys, "sync")
    saved = state.read_json("roadmap-state.json")
    assert saved["schema_version"] == 2
    assert set(saved["totals"]) == {"open_prs", "unknown_prs", "release_prs", "release_prs_linked"}
    assert saved["pr_hygiene"]["missing_prs_exceeded"] is exceeded
    assert saved["pr_hygiene"]["missing_prs_count"] == missing
    assert saved["totals"]["unknown_prs"] == missing
    assert "other-org/app#1" in saved["graph"]["prs"]
    assert saved["graph"]["coverage"]["github"] is not (failed or extra_failed)
    assert code == exit_code and output.keys() == SYNC_KEYS and output["open_prs"] == count
    assert output["pr_hygiene_code"] == ("missing_prs" if exceeded else None)


@pytest.mark.parametrize("age,code,unknown,exit_code", [
    (timedelta(minutes=5), None, 0, 0),
    (timedelta(hours=3, minutes=31), "expired", 3, 3),
    (None, "unavailable", 3, 3),
])
def test_sync_says_why_every_pr_is_unknown(state, monkeypatch, capsys, age, code, unknown, exit_code):
    cfg, client, _ = sources(monkeypatch, count=3, data=payloads())
    cfg.pr_hygiene["base_url"] = "https://example.com"
    published = None if age is None else isoformat(NOW - age)

    monkeypatch.setattr(cli, "sync", lambda config, guard, github: sync.sync(
        config, guard, github, now=NOW, hygiene_reader=partial(read_snapshot, fetch=hygiene_feed(published))))

    exit_status, output = result(state, capsys, "sync")

    assert (exit_status, output["open_prs"], output["unknown_prs"]) == (exit_code, 3, unknown)
    assert output["pr_hygiene_code"] == code
    assert output["pr_hygiene_age_minutes"] == (None if age is None else age // timedelta(minutes=1))
    assert output["release_prs"] == 3


@pytest.mark.parametrize("seeded", [False, True])
def test_old_history_is_untouched_and_graph_history_continues(state, monkeypatch, seeded):
    old = payloads(epics=[epic(101, holds=["D-1"])], decisions=[decision(1)])
    data = payloads(epics=[epic(101, holds=["D-1"]), epic(102, holds=["D-2"])],
                    decisions=[decision(1), decision(2, age=8)])
    old_files = {f"history/2026-12-{day}.json": f'{{ "schema_version": 1, "day": {day} }}\n'.encode()
                 for day in range(16, 20)}
    for path, raw in old_files.items():
        state.write_text(path, raw.decode())
    state.write_json("roadmap-state.json", {"schema_version": 1, "generated_at": "2026-12-19T09:00:00Z"})
    with pytest.raises(ValueError, match="version 2"):
        load_snapshot(state, "platform")
    if seeded:
        cfg, client, hygiene = sources(monkeypatch, data=old)
        yesterday = NOW - timedelta(days=1)
        hygiene.endpoint_timestamps = dict.fromkeys(hygiene.endpoint_timestamps, isoformat(yesterday))
        hygiene.repo_data[REPO]["data_as_of"] = isoformat(yesterday)
        other = type(state)(state.team_root.parents[2] / "pilot", "platform")
        sync.sync(cfg, other, client, now=yesterday, hygiene_reader=lambda *a, **k: hygiene)
        path = "graph-history/2026-12-20.json"
        state.write_text(path, other.read_bytes(path).decode())
    cfg, client, hygiene = sources(monkeypatch, data=data)
    sync.sync(cfg, state, client, now=NOW, hygiene_reader=lambda *a, **k: hygiene)
    saved = state.read_json("roadmap-state.json")
    assert saved["graph"]["schema_version"] == 1
    assert saved["graph"]["action_days"]["decide:D-1"] == (2 if seeded else 1)
    assert bool(saved["graph"]["delta"]["baseline_at"]) is seeded
    assert saved["graph"]["delta"]["opened"] == (["D-2"] if seeded else [])
    assert set(state.list_dir("history")) == {Path(p).name for p in old_files}
    assert all(state.read_bytes(p) == raw for p, raw in old_files.items())


@pytest.mark.parametrize("failure", ["roadmap", "decisions", "graph"])
def test_partial_sync_and_legacy_local_file(state, monkeypatch, capsys, failure):
    data = payloads()
    if failure != "graph":
        data[failure] = {}
    sources(monkeypatch, data=data)
    if failure == "graph":
        def fail(*args):
            raise ValueError("Synthetic invalid graph")

        monkeypatch.setattr(sync, "build_graph", fail)
    channel = "C" + "1" * 9
    state.write_text("local.yml", f"schema_version: 1\nteam: platform\nslack:\n  channel_id: {channel}\n"
                     "  orca_target: {obsolete: true}\n")
    assert load_local(state).slack_channel == channel
    code, output = result(state, capsys, "sync")
    assert code == 3 and output.keys() == SYNC_KEYS and output["status"] == "partial"


def test_show_cached_filters_and_state_root(state, capsys, monkeypatch, tmp_path):
    sources(monkeypatch)
    graph = build(monkeypatch)
    graph["prs"][key(801)]["hygiene"]["objectors"] = ["sample-objector"]
    state.write_json("roadmap-state.json", signal_snapshot(graph) | {"schema_version": 2})
    before = state.read_bytes("roadmap-state.json")
    monkeypatch.setattr(cli, "clock", lambda: NOW + timedelta(days=100))
    monkeypatch.setenv("DASH_ROADMAP_STATE_DIR", str(tmp_path / "bot"))
    monkeypatch.setenv("DASH_ROADMAP_DEV_STATE_DIR", str(state.team_root.parent.parent))
    monkeypatch.setenv("DASH_ROADMAP_DECISIONS_TOKEN", "test-token")
    for flags in (["--owner", "dev-b"], ["--mine"], ["--epic", "R-102"], ["--release", "5.2"]):
        assert cli.main(["show", "--team", "platform", "--format", "json", *flags]) == 0
        view = json.loads(capsys.readouterr().out)
        assert "cached" in " ".join(view["warnings"]).lower()
        assert "coverage" in view and key(801) in json.dumps(view)
        if flags[0] != "--release":
            assert "R-102" in json.dumps(view) and "R-130" not in json.dumps(view)
    for login in ("decider-e", "SAMPLE-OBJECTOR"):
        assert invoke(state, "show", "--owner", login, "--format", "json") == 0
        view = json.loads(capsys.readouterr().out)
        assert {pr["key"] for pr in view["prs"]} == {key(801)}
        assert all(login.casefold() in [actor.casefold() for actor in row["actors"]] for row in view["actions"])
        if login == "decider-e":
            assert view["actions"]
    assert invoke(state, "show", "--release", "5.3", "--format", "json") == 0
    view = json.loads(capsys.readouterr().out)
    assert [epic["id"] for epic in view["epics"]] == ["R-130"]
    assert [pr["key"] for pr in view["prs"]] == [key(830)]
    assert invoke(state, "show") == 0
    assert "cached" in capsys.readouterr().out.lower()
    assert list(state.team_root.iterdir()) == [state.team_root / "roadmap-state.json"]
    assert state.read_bytes("roadmap-state.json") == before
    assert invoke(state, "show", "--epic", "5.2/pq-tls") != 0
    assert "Use the R-n id from the register roadmap." in capsys.readouterr().err
    monkeypatch.setattr(cli, "DEFAULT_STATE_DIR", str(state.team_root.parent.parent))
    assert invoke(state, "show", "--refresh") == 2
    capsys.readouterr()
    assert result(state, capsys, "show") == (2, {"ok": False, "error_code": "bot_safe_command_refused"})


def test_show_missing_and_refresh_without_register(state, monkeypatch, capsys):
    monkeypatch.delenv("DASH_ROADMAP_DECISIONS_TOKEN", raising=False)
    sources(monkeypatch, count=1, data=payloads() | {"roadmap": {}, "decisions": {}})
    assert invoke(state, "show") == 1
    assert "--refresh" in capsys.readouterr().err
    assert invoke(state, "show", "--refresh", "--format", "json") == 3
    view = json.loads(capsys.readouterr().out)
    assert not view["epics"] and key(1) in json.dumps(view)
    assert "Decisions Register is not connected. Set DASH_ROADMAP_DECISIONS_TOKEN." in view["warnings"]
    assert invoke(state, "show") == 0
    text = capsys.readouterr().out
    assert key(1) in text and "(untracked)" not in text
    assert view["untracked_prs"] == []


@pytest.mark.parametrize("filters", [(), ("--owner", "decider-e"), ("--mine",)])
def test_show_preserves_cross_epic_decision_batches(state, monkeypatch, capsys, filters):
    _, client, _ = sources(monkeypatch)
    client.get = lambda _: {"login": "decider-e"}
    state.write_json("roadmap-state.json", signal_snapshot(build(monkeypatch)))
    monkeypatch.setenv("DASH_ROADMAP_DECISIONS_TOKEN", "test-token")
    monkeypatch.setattr(cli, "clock", lambda: NOW)
    assert invoke(state, "show", "--format", "json", *filters) == 0
    view = json.loads(capsys.readouterr().out)
    decisions = {row["target"]: row for row in view["actions"] if row["kind"] == "decide"}
    other = decisions["batch:decider-e:P2:other"]
    assert {row["target"] for row in other["members"]} == {f"D-{n}" for n in range(6, 12)}
    targets = ", ".join(row["target"] for row in other["members"])
    assert f"P2 decide {targets} · decider-e" in render_show(view).splitlines()


def test_show_filters_batch_members_by_epic(state, monkeypatch, capsys):
    state.write_json("roadmap-state.json", signal_snapshot(build(monkeypatch)))
    monkeypatch.setenv("DASH_ROADMAP_DECISIONS_TOKEN", "test-token")
    monkeypatch.setattr(cli, "clock", lambda: NOW)
    assert invoke(state, "show", "--format", "json", "--epic", "R-107") == 0
    view = json.loads(capsys.readouterr().out)
    decisions = {member["target"] for row in view["actions"] if row["kind"] == "decide"
                 for member in (row["members"] or [row])}
    assert decisions == {"D-8", "D-9"}


@pytest.mark.parametrize("mine", [False, True])
def test_show_keeps_owned_actions_for_other_authors_prs(state, monkeypatch, capsys, mine):
    _, client, _ = sources(monkeypatch)
    state.write_json("roadmap-state.json", signal_snapshot(build(monkeypatch)))
    monkeypatch.setenv("DASH_ROADMAP_DECISIONS_TOKEN", "test-token")
    monkeypatch.setattr(cli, "clock", lambda: NOW)
    for login in ("decider-e", "lead-a"):
        client.get = lambda _, login=login: {"login": login}
        filters = ("--mine",) if mine else ("--owner", login)
        assert invoke(state, "show", "--format", "json", *filters) == 0
        view = json.loads(capsys.readouterr().out)
        rows = {(row["kind"], row["target"]): row for row in view["actions"]}
        visible_prs = {pr["key"] for pr in view["prs"]}
        if login == "decider-e":
            assert key(809) not in visible_prs
            assert rows["decide", "D-14"]["cls"] == 0
        else:
            track = rows["track", "author:dev-f"]
            assert set(track["refs"]) == {key(n) for n in range(820, 823)}
            assert visible_prs.isdisjoint(track["refs"])
            [review] = [row for row in rows.values() if row["kind"] == "unblock-review"]
            assert dict(review["facts"])["approver"] == "rev-d"
            assert visible_prs.isdisjoint(review["refs"])
            closed = rows["close-out", "batch:lead-a:P2:other"]
            assert {row["target"] for row in closed["members"]} == {"R-103", "R-104", "R-105"}


def test_show_refresh_uses_default_developer_root(state, monkeypatch, capsys, tmp_path):
    sources(monkeypatch, count=1, data=payloads())
    monkeypatch.setenv("DASH_ROADMAP_DECISIONS_TOKEN", "test-token")
    monkeypatch.setattr(cli, "clock", lambda: NOW)
    monkeypatch.setattr("dash_roadmap.dev_workflow.DEFAULT_DEV_STATE_DIR", str(state.team_root.parents[1]))
    monkeypatch.setattr(cli, "DEFAULT_STATE_DIR", str(tmp_path / "bot"))
    monkeypatch.delenv("DASH_ROADMAP_DEV_STATE_DIR", raising=False)
    monkeypatch.setenv("DASH_ROADMAP_STATE_DIR", str(tmp_path / "scheduled"))
    assert cli.main(["show", "--team", "platform", "--refresh"]) == 0
    assert key(1) in capsys.readouterr().out
    assert state.read_json("roadmap-state.json")["totals"]["open_prs"] == 1
    assert not (tmp_path / "bot").exists() and not (tmp_path / "scheduled").exists()
    alias = tmp_path / "alias"
    (tmp_path / "bot").mkdir()
    alias.symlink_to(tmp_path / "bot", target_is_directory=True)
    assert cli.main(["show", "--team", "platform", "--state-dir", str(alias), "--refresh"]) == 2


def test_fetch_and_drift_bot_safe_keys(state, monkeypatch, capsys):
    sources(monkeypatch)
    state.write_json("roadmap-state.json", signal_snapshot(build(monkeypatch)) | {"schema_version": 2})
    monkeypatch.setattr(cli, "fetch_transcripts", lambda *a, **k: {
        "team": "platform", "dry_run": True, "listed": 0, "already_processed": 0, "fetched": [],
        "would_fetch": [], "skipped": [], "last_modified_time": STAMP})
    monkeypatch.setattr(cli, "run_drift", lambda *a, **k: {
        "team": "platform", "dry_run": True, "written": False, "findings": 0,
        "rejected_findings": [], "annotations_dropped": 0})
    code, fetched = result(state, capsys, "fetch-transcripts", "--dry-run")
    assert code == 0 and fetched.keys() == set("""ok team status dry_run listed already_processed fetched
        would_fetch skipped skipped_stubs calendar_events calendar_docs search_files last_modified_time""".split())
    code, drifted = result(state, capsys, "drift", "--input-report", "candidate.json", "--dry-run")
    assert code == 0 and drifted.keys() == set("""ok team status dry_run written findings rejected_findings
        annotations_dropped""".split())


def test_bridge_has_no_retired_imports():
    tree = ast.parse((ROOT / "tests/test_orca_bridge.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module != "test_sync_digest"
            assert all(alias.name not in {"render", "load_verified_drift"} for alias in node.names)


@pytest.fixture
def delivery(state, monkeypatch):
    graph = build(monkeypatch)
    state.write_json("roadmap-state.json", signal_snapshot(graph) | {"schema_version": 2})
    monkeypatch.setenv("DASH_ROADMAP_SLACK_CHANNEL_ID", "C" + "1" * 9)
    monkeypatch.setenv(slack.ENV_TOKEN, "test-token")
    current = [NOW]
    calls = []
    monkeypatch.setattr(cli, "clock", lambda: current[0])

    def send(payload, channel, token):
        calls.append(payload)
        return {"ok": True, "channel_redacted": "C…", "ts": "1.2", "chars": len(payload["text"])}

    monkeypatch.setattr(slack, "send_message", send)
    return current, calls, send


@pytest.mark.parametrize("outcome", ["delivered", "partial", "uncertain"])
def test_same_day_guard_claims_every_outcome(state, delivery, monkeypatch, capsys, outcome):
    current, calls, send = delivery
    if outcome == "partial":
        original = cli.Card.build

        def with_reply(self):
            parent, _, urls = original(self)
            return parent, [{"text": "Proof", "blocks": [{"type": "section", "text": {"type": "plain_text",
                                                                                   "text": "Proof"}}]}], urls

        monkeypatch.setattr(cli.Card, "build", with_reply)
    def send_or_fail(payload, channel, token):
        if outcome == "uncertain" or "thread_ts" in payload:
            calls.append(payload)
            raise SlackError("Synthetic failure")
        return send(payload, channel, token)

    monkeypatch.setattr(slack, "send_message", send_or_fail)
    code, data = result(state, capsys, "digest", "--post-slack")
    assert code == int(outcome != "delivered")
    if outcome == "delivered":
        assert data.keys() == CARD_KEYS | {"channel_redacted", "ts", "chars", "main_posted",
                                          "evidence_attempted", "evidence_posted", "evidence_chunks_posted"}
    marker = state.read_json(f"delivery/{NOW.date()}.json")
    assert marker == {"attempted_at": STAMP, "outcome": outcome}
    previous = len(calls)
    assert result(state, capsys, "digest", "--post-slack") == DUPLICATE
    assert len(calls) == previous
    code, data = result(state, capsys, "digest", "--summary-only")
    assert code == 0 and data.keys() == CARD_KEYS
    current[0] += timedelta(days=1)
    monkeypatch.setattr(slack, "send_message", send)
    assert result(state, capsys, "digest", "--post-slack")[0] == 0


@pytest.mark.parametrize("first,blocked", [
    (datetime(2026, 12, 21, 23, 59, 59, tzinfo=UTC), False),
    (datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC), True),
])
def test_utc_schedule_boundary(state, delivery, capsys, first, blocked):
    current, calls, _ = delivery
    current[0] = first
    assert result(state, capsys, "digest", "--post-slack")[0] == 0
    assert state.list_dir("delivery") == [f"{first.date()}.json"]
    current[0] = datetime(2026, 12, 22, 8, 10, tzinfo=UTC)
    scheduled = result(state, capsys, "digest", "--post-slack")
    if blocked:
        assert scheduled == DUPLICATE
    else:
        assert scheduled[0] == 0
    current[0] = datetime(2026, 12, 22, 20, 10, tzinfo=UTC)
    assert result(state, capsys, "digest", "--post-slack") == DUPLICATE
    assert len(calls) == (1 if blocked else 2)


def test_invalid_and_offline_digests_do_not_claim(state, delivery, monkeypatch, capsys):
    with monkeypatch.context() as patch:
        patch.setattr(cli.Card, "build", lambda self: ({}, [], {}))
        assert result(state, capsys, "digest", "--post-slack")[0] == 1
    assert result(state, capsys, "digest", "--summary-only")[0] == 0
    assert invoke(state, "digest", "--slack-blocks-file", "card.json") == 0
    assert not state.list_dir("delivery") and not delivery[1]


def test_delivery_retention_preserves_the_active_claim(state, delivery, capsys):
    for offset in range(1, 31):
        date = (NOW + timedelta(days=offset)).date()
        state.write_json(f"delivery/{date}.json", {"attempted_at": f"{date}T09:00:00Z", "outcome": "delivered"})
    assert result(state, capsys, "digest", "--post-slack")[0] == 0
    assert len(state.list_dir("delivery")) == 30
    assert state.read_json(f"delivery/{NOW.date()}.json")["outcome"] == "delivered"
    assert result(state, capsys, "digest", "--post-slack") == DUPLICATE


def test_delivery_still_sends_when_pruning_fails(state, delivery, monkeypatch, capsys):
    def fail_prune(*args, **kwargs):
        raise OSError("Synthetic prune error")

    monkeypatch.setattr(type(state), "prune_history", fail_prune)
    code, data = result(state, capsys, "digest", "--post-slack")
    assert code == 0 and data["main_posted"] is True
    assert len(delivery[1]) == 1
    assert state.read_json(f"delivery/{NOW.date()}.json")["outcome"] == "delivered"
    assert result(state, capsys, "digest", "--post-slack") == DUPLICATE


@pytest.mark.parametrize("error", [OSError, ValueError])
def test_delivery_receipt_survives_marker_update_failure(state, delivery, monkeypatch, capsys, error):
    write_json = type(state).write_json

    def fail_update(guard, path, data):
        if path.startswith("delivery/") and data["outcome"] == "delivered":
            raise error("Synthetic marker update error")
        return write_json(guard, path, data)

    monkeypatch.setattr(type(state), "write_json", fail_update)
    code, data = result(state, capsys, "digest", "--post-slack")
    assert code == 0 and data["main_posted"] is True and data["ts"] == "1.2"
    assert len(delivery[1]) == 1
    assert state.read_json(f"delivery/{NOW.date()}.json")["outcome"] == "uncertain"
    assert result(state, capsys, "digest", "--post-slack") == DUPLICATE


def test_overlapping_deliveries_claim_before_first_send(state, delivery, monkeypatch, capsys):
    _, calls, send = delivery
    started, finish = Event(), Event()

    def blocked_send(*args):
        started.set()
        assert finish.wait(5)
        return send(*args)

    monkeypatch.setattr(slack, "send_message", blocked_send)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(invoke, state, "digest", "--post-slack", "--bot-safe")
        try:
            assert started.wait(5)
            second = pool.submit(invoke, state, "digest", "--post-slack", "--bot-safe")
            assert second.result(timeout=4) == 1
            assert json.loads(capsys.readouterr().out) == DUPLICATE[1]
        finally:
            finish.set()
        assert first.result(timeout=5) == 0
    assert len(calls) == 1
