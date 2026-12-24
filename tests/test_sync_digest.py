
import hashlib
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_pr_hygiene import EXPIRED, NOW, make_feed

from dash_roadmap import slack
from dash_roadmap.bootstrap import FIELD
from dash_roadmap.cli import main
from dash_roadmap.digest import render
from dash_roadmap.drift import (
    REPORT_FOLDER_KEY,
    active_transcripts,
    load_verified_drift,
    transcript_reader,
    verify_drift_report,
)
from dash_roadmap.drive_transcripts import CURSOR, empty_cursor
from dash_roadmap.github_client import IncompleteReadError
from dash_roadmap.pr_hygiene import read_snapshot
from dash_roadmap.state_guard import UnsafeStatePathError
from dash_roadmap.sync import epic_keys, read_saved_snapshot, sync

EPIC = "5.2/pq-dashpay"
PRIMARY = "dashpay/platform"
OTHER = "dashpay/tenderdash"


def gh_identity(repo, number):
    return {"id": f"{repo}-{number}", "repository": {"nameWithOwner": repo.upper()}, "number": number}


def live_pr(repo, number, body="", *, closing=(), base="v5.2-dev", milestone=None):
    return gh_identity(repo, number) | {
        "title": "Open pull request", "body": body, "baseRefName": base,
        "author": {"login": "QuantumExplorer"}, "isDraft": False,
        "closing_issues": list(closing), "milestone": {"title": milestone} if milestone else None,
        "mergeable": "MERGEABLE", "reviewDecision": "APPROVED",
    }


def hygiene_pr(repo, number, stage="mergeable"):
    return {"repo": repo.upper(), "key": f"{repo}#{number}", "number": number, "stage": stage,
            "engine_state": "ready-to-merge" if stage == "mergeable" else "ready-for-human",
            "asks": [], "objectors": [], "blockers": [], "lateness": None, "since": None,
            "next_action": "Merge"}


def text_value(text):
    return {"__typename": "ProjectV2ItemFieldTextValue", "text": text}


def select_value(name):
    return {"__typename": "ProjectV2ItemFieldSingleSelectValue", "name": name}


class GitHub:
    def __init__(self, platform):
        self.platform = platform
        self.write = Mock()
        self.repo_reads = {}
        self.issue = gh_identity(PRIMARY, 17) | {
            "title": "Canonical epic", "body": f"<!-- dash-roadmap-epic: platform/{EPIC} -->",
            "authorAssociation": "OWNER",
        }
        self.item = {
            "id": "item", "project": {"id": "project"}, "status": select_value("In Progress"),
            "health": select_value("On Track"), "gate": select_value(platform.active_gates[0]),
            "summary": text_value("Old good summary"), "isArchived": False,
            "content": {"__typename": "Issue", "id": self.issue["id"]},
        }

    def project(self, org, number):
        return {"id": "project"}

    def fields(self, project_id):
        return [{"id": "summary", "name": "PR Hygiene Summary", "__typename": FIELD, "dataType": "TEXT"}]

    def project_items(self, project_id, names):
        return [self.item.copy()]

    def project_item(self, item_id, names):
        return self.item.copy()

    def issues(self, repo):
        return [self.issue]

    def subissues(self, issue_id):
        if issue_id == self.issue["id"]:
            return [gh_identity(OTHER, 50)]
        if issue_id == f"{OTHER}-50":
            return [gh_identity(OTHER, 51)]
        return []

    def open_prs(self, repo):
        values = self.repo_reads.get(repo, [])
        if isinstance(values, Exception):
            raise values
        return values

    def update_item(self, project_id, item_id, field_id, value):
        self.write(project_id, item_id, field_id, value)
        self.item["summary"] = text_value(value["text"])


def read(platform, state, github, feed, *, now=NOW, **options):
    def reader(settings, repos, now):
        return read_snapshot(settings, repos, now=now, fetch=lambda _, name: feed[name])
    return sync(platform, state, github, hygiene_reader=reader, now=now, **options)


def snapshot_epic(state, key=EPIC):
    return next(epic for epic in state.read_json("roadmap-state.json")["epics"] if epic["key"] == key)


def test_trailer_precedes_issue_link_and_override(platform):
    body = "Roadmap: 5.3/native-randomness\nRoadmap: 8.0/state-sync\r\nFixes #17"
    pr = live_pr(PRIMARY, 6807, body, closing=[gh_identity(PRIMARY, 17)])
    identity, linked = (PRIMARY, 6807), {(PRIMARY, 17): {"5.2/pq-identity-keys"}}
    assert epic_keys(platform, pr, identity, linked) == ["5.3/native-randomness", "8.0/state-sync"]
    pr["body"] = "Roadmap: typo\nFixes #17"
    assert epic_keys(platform, pr, identity, linked) == ["5.2/pq-identity-keys"]
    pr["closing_issues"] = []
    pr["body"] = "Roadmap: typo\n"
    assert epic_keys(platform, pr, identity, linked) == [EPIC]


def test_cross_repo_number_collision_local_references_and_subissues(platform, state):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 6807)]
    github.repo_reads[OTHER] = [
        live_pr(OTHER, 6807, "Refs #17", milestone="v5.2.0"),
        live_pr(OTHER, 22, "Fixes DASHPAY/platform#17"),
        live_pr(OTHER, 23, "Refs #51"),
        live_pr(OTHER, 24, closing=[gh_identity(OTHER, 51)]),
        live_pr(OTHER, 25, "Refs third-repo#17", milestone="v5.2.0"),
    ]
    feed["prs"]["prs"] = [hygiene_pr(repo, row["number"], "review" if repo == OTHER else "mergeable")
                          for repo, rows in github.repo_reads.items() for row in rows]
    report = read(platform, state, github, feed)
    snapshot = state.read_json("roadmap-state.json")
    assert report["open_prs"] == 6 and report["unmapped_prs"] == 2
    assert {pr["key"] for pr in snapshot["unmapped_prs"]} == {
        f"{OTHER}#6807", f"{OTHER}#25",
    }
    assert {pr["key"] for pr in snapshot_epic(state)["linked_prs"]} == {
        f"{PRIMARY}#6807", f"{OTHER}#22", f"{OTHER}#23", f"{OTHER}#24",
    }
    assert snapshot_epic(state)["linked_prs"][0]["stage"] == "mergeable"
    assert all(pr["stage"] == "review" for pr in snapshot["unmapped_prs"])


@pytest.mark.parametrize("failure", ["old-repo", "old-people", "mixed", "missing-pr", "stale-repo", "github"])
def test_degraded_data_suppresses_dependent_actions_and_writeback(platform, state, failure):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 6807)]
    feed["prs"]["prs"] = [hygiene_pr(PRIMARY, 6807)]
    if failure == "old-repo":
        feed["repos"]["repos"][0]["data_as_of"] = EXPIRED
    elif failure == "old-people":
        feed["people"]["generated_at"] = EXPIRED
    elif failure == "mixed":
        feed["prs"]["generated_at"] = "2026-12-15T09:30:00Z"
    elif failure == "missing-pr":
        feed["prs"]["prs"].clear()
    elif failure == "stale-repo":
        feed["repos"]["repos"][0]["stale"] = True
    else:
        github.repo_reads[OTHER] = IncompleteReadError("missing nested page")
    report = read(platform, state, github, feed, sync_project=True, apply=True)
    epic = snapshot_epic(state)
    snapshot = state.read_json("roadmap-state.json")
    assert not epic["hygiene_complete"] and epic["derived_health"] == "Unknown"
    assert not any(action["epic_key"] == EPIC for action in snapshot["recommended_actions"])
    assert report["summary_updates"] == []
    github.write.assert_not_called()
    if failure == "github":
        assert report["github_read_errors"] == {OTHER: "missing nested page"}
    else:
        assert epic["linked_prs"][0]["hygiene_status"] == "unknown"
        assert epic["linked_prs"][0]["hygiene_error"] == (
            "missing_from_pr_hygiene" if failure == "missing-pr" else "pr_hygiene_unavailable"
        )
    assert "Warning" in render(snapshot)


def test_complete_sync_writes_only_changed_summary_and_preserves_human_clears(platform, state):
    github, feed = GitHub(platform), make_feed(platform)
    github.item["health"] = None
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 6807)]
    feed["prs"]["prs"] = [hygiene_pr(PRIMARY, 6807)]
    report = read(platform, state, github, feed, sync_project=True)
    assert report["applied_summaries"] == []
    github.write.assert_not_called()
    plan = report["summary_updates"][0]
    assert plan == {"epic_key": EPIC, "item_id": "item", "value": "1 open PR, 0 late (1 mergeable)"}
    assert snapshot_epic(state)["health"] is None
    snapshot = state.read_json("roadmap-state.json")
    assert snapshot["totals"] == {"open_prs": 1, "linked_prs": 1, "unmapped_prs": 0, "unknown_prs": 0}
    assert snapshot["pr_hygiene"]["available"] and snapshot["recommended_actions"][0]["kind"] == "merge_ready"
    assert len(snapshot["gates"]) == 9 and len(snapshot["epics"]) == 18
    owner = next(row for row in snapshot["owners"] if row["login"] == "QuantumExplorer")
    assert owner["owed_reviews_count"] == owner["active_prs"] == owner["late_prs_count"] == 0
    assert owner["slot_limit"] == 5 and owner["slot_capped"] is False and owner["hygiene_available"]
    assert snapshot["active_gates"] == platform.active_gates
    report = read(platform, state, github, feed, now=NOW + timedelta(seconds=1), sync_project=True, apply=True)
    assert report["applied_summaries"] == [EPIC]
    github.write.assert_called_once_with("project", "item", "summary", {"text": plan["value"]})
    again = read(platform, state, github, feed, now=NOW + timedelta(seconds=2), sync_project=True, apply=True)
    assert again["summary_updates"] == []


def test_missing_pr_only_invalidates_its_authors_lateness(platform, state):
    github, feed = GitHub(platform), make_feed(platform)
    unseen_pr = live_pr(PRIMARY, 6807)
    known_pr = live_pr(PRIMARY, 300) | {"author": {"login": "shumkov"}}
    github.repo_reads[PRIMARY] = [unseen_pr, known_pr]
    feed["prs"]["prs"] = [hygiene_pr(PRIMARY, 300) | {"lateness": "late"}]
    for number in range(301, 309):
        github.repo_reads[PRIMARY].append(live_pr(PRIMARY, number, base="master"))
        feed["prs"]["prs"].append(hygiene_pr(PRIMARY, number))
    feed["people"]["people"] = [
        {"login": "QuantumExplorer", "wip": {PRIMARY: 5}, "owes": [{"pr": f"{PRIMARY}#300"}]},
        {"login": "shumkov", "wip": {PRIMARY: 2}, "owes": []},
    ]
    read(platform, state, github, feed)
    snapshot = state.read_json("roadmap-state.json")
    owners = {owner["login"]: owner for owner in snapshot["owners"]}
    affected, other = owners["QuantumExplorer"], owners["shumkov"]
    assert affected["hygiene_available"]
    assert (affected["owed_reviews_count"], affected["active_prs"], affected["slot_limit"]) == (1, 5, 5)
    assert affected["slot_capped"] is True and affected["late_prs_count"] is None
    assert other["active_prs"] == 2 and other["late_prs_count"] == 1
    assert any(action["kind"] == "slot_capped" and action["actors"] == ["QuantumExplorer"]
               for action in snapshot["recommended_actions"])


def test_recommendation_actors_have_stable_order_for_equal_casefold_logins(platform, state):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 6807)]
    feed["prs"]["prs"] = [hygiene_pr(PRIMARY, 6807) | {
        "lateness": "late", "objectors": ["abc", "ABC", "Abc", "ABc"],
        "asks": [{"area": "review", "approvers": ["aBc", "aBC", "abC", "AbC"]}],
    }]
    read(platform, state, github, feed)
    action = next(row for row in state.read_json("roadmap-state.json")["recommended_actions"]
                  if row["kind"] == "late_blocking_pr")
    assert action["actors"] == ["ABC", "ABc", "AbC", "Abc", "aBC", "aBc", "abC", "abc"]


@pytest.mark.parametrize("incomplete_github", [False, True])
def test_unmapped_prs_are_counted_without_recommending_mapping(platform, state, incomplete_github):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, number) for number in range(200, 205)]
    feed["people"]["generated_at"] = EXPIRED
    if incomplete_github:
        github.repo_reads[OTHER] = IncompleteReadError("missing nested PR page")
    read(platform, state, github, feed)
    snapshot = state.read_json("roadmap-state.json")
    assert not any(action["kind"] == "unmapped_prs" for action in snapshot["recommended_actions"])
    assert snapshot["board_freshness"]["unmapped_in_scope_prs"] == 5


@pytest.mark.parametrize("incomplete_project", [False, True])
def test_unattached_epics_do_not_count_seeded_status_as_progress(platform, state, incomplete_project):
    github, feed = GitHub(platform), make_feed(platform)
    key = "5.2/pq-identity-keys"
    github.issue["body"] = f"<!-- dash-roadmap-epic: platform/{key} -->"
    if incomplete_project:
        github.project_items = Mock(side_effect=IncompleteReadError("incomplete project items"))
    else:
        github.project_items = Mock(return_value=[])
    read(platform, state, github, feed)
    epic = snapshot_epic(state, key)
    assert epic["issue_number"] == 17 and epic["project_item_id"] is None
    assert epic["status"] is None and epic["health"] is None
    snapshot = state.read_json("roadmap-state.json")
    gate = next(gate for gate in snapshot["gates"] if gate["name"] == epic["gate"])
    assert (gate["epics_done"], gate["epics_total"]) == (0, 9)


def test_digest_neutralizes_mrkdwn_and_retains_warning_and_canonical_links(platform, state):
    github, feed = GitHub(platform), make_feed(platform)
    feed["people"]["generated_at"] = EXPIRED
    injected = "> *strong* _em_ ~strike~ " + chr(96) + "code" + chr(96) + "\n&<@who>\x00\u202E"
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 200 + i) | {"title": injected} for i in range(100)]
    read(platform, state, github, feed)
    snapshot = state.read_json("roadmap-state.json")
    snapshot["unmapped_prs"][0]["url"] = "https://untrusted.example/fake"
    payload = render(snapshot, "json")
    text = payload.pop("text")
    assert payload == {"parse": "none", "link_names": False, "unfurl_links": False, "unfurl_media": False}
    assert text == render(snapshot, "slack")
    assert len(text) < 3900 and len(text.encode()) < 3900
    assert "Warning: PR Hygiene snapshot unavailable" in text.splitlines()[1]
    assert "＊strong＊ ＿em＿ ～strike～ ｀code｀ &amp;&lt;@who&gt;" in text
    assert "\x00" not in text and "\u202e" not in text and "untrusted.example" not in text
    assert "<https://github.com/dashpay/platform/pull/200|dashpay/platform#200>" in text
    assert text.endswith("<https://github.com/orgs/dashpay/projects/3|Roadmap Project> · "
                         "<https://pr-hygiene.services.dash.org/|PR Hygiene dashboard>")
    assert "[Roadmap Project](https://github.com/orgs/dashpay/projects/3)" in render(snapshot, "markdown")


def test_long_escaped_field_cannot_push_footer_or_warning_outside_budget(platform, state):
    github, feed = GitHub(platform), make_feed(platform)
    feed["people"]["generated_at"] = EXPIRED
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 200) | {"title": "&" * 5000}]
    read(platform, state, github, feed)
    snapshot = state.read_json("roadmap-state.json")
    text = render(snapshot)
    assert len(text) < 3900
    assert "Warning:" in text and text.endswith("PR Hygiene dashboard>")
    assert "&amp;" * 100 not in text


@pytest.mark.parametrize("format_", ["slack", "markdown"])
def test_digest_stops_at_first_over_budget_line_and_drops_orphan_heading(platform, state, format_):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [
        live_pr(PRIMARY, 200) | {"title": "😀" * 1000},
        live_pr(PRIMARY, 201) | {"title": "Later short title"},
    ]
    read(platform, state, github, feed)
    snapshot = state.read_json("roadmap-state.json")
    before = render(snapshot, format_)
    assert "Unmapped PRs (2)" not in before
    assert "Later short title" not in before
    assert len(before.encode()) < 3900 and "PR Hygiene dashboard" in before

    snapshot["unmapped_prs"].insert(0, snapshot["unmapped_prs"][1] | {"title": "First short title"})
    after = render(snapshot, format_)
    assert "Unmapped PRs (3)" in after and "First short title" in after
    assert "Later short title" not in after


FOLDER = "synthetic-drive-folder-0001"
CHANNEL = (Path(__file__).parent / "fixtures" / "synthetic-slack-ids.txt").read_text().split()[0]
SLACK_TOKEN = "xox" + "b-synthetic-bot-token"
HOSTILE = "> *ship it* _now_ ~never~ " + chr(96) + "rm" + chr(96) + " <!channel> & <https://evil.example|click>"


def drift_fixture(platform, state, transcript=None, *, findings=None, unmapped=0):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 6807)]
    github.repo_reads[PRIMARY] += [live_pr(PRIMARY, 300 + i) | {"title": "x" * 80} for i in range(unmapped)]
    feed["prs"]["prs"] = [hygiene_pr(PRIMARY, 6807) | {"since": "2026-12-14T09:00:00Z"}]
    read(platform, state, github, feed)
    snapshot = state.read_json("roadmap-state.json")
    transcript = transcript or f"Alice: {HOSTILE}\nBob: fine\n"
    state.write_bytes("transcripts/standup-1.txt", transcript.encode())
    digest = hashlib.sha256(transcript.encode()).hexdigest()
    cursor = empty_cursor("platform", FOLDER)
    cursor["files"]["standup-1"] = {"name": "Standup", "mime_type": "text/plain",
                                    "modified_time": "2026-12-15T09:00:00Z", "sha256": digest,
                                    "saved_file": "transcripts/standup-1.txt", "byte_size": len(transcript.encode())}
    state.write_json(CURSOR, cursor)
    cite = {"type": "transcript", "transcript_file_id": "standup-1", "transcript_sha256": digest,
            "speaker": "Alice *boss*", "quote": HOSTILE}
    pr_cite = {"type": "snapshot", "pr_key": f"{PRIMARY}#6807", "stage": "mergeable", "age_hours": 25}
    findings = findings if findings is not None else [
        {"classification": "slipping", "summary": "*Urgent* <!here> wallet slips", "recommended_action": "_Merge_ it",
         "citations": [pr_cite, cite]},
    ]
    candidate = {"schema_version": 1, "team": "platform", "snapshot_generated_at": snapshot["generated_at"],
                 "findings": findings}
    allowed = active_transcripts(state, "platform", FOLDER)
    # Seed a legacy report, including mixed citations saved before hygiene masking.
    legacy = {key: value for key, value in snapshot.items() if key != "graph"}
    report = verify_drift_report(candidate, legacy, transcript_reader(state, allowed), now=NOW)
    report[REPORT_FOLDER_KEY] = FOLDER
    state.write_json("drift-report.json", report)
    return snapshot


def test_digest_drift_section_neutralizes_hostile_quotes(platform, state):
    snapshot = drift_fixture(platform, state)
    drift = load_verified_drift(snapshot, state, FOLDER)
    assert len(drift[0]) == 1 and drift[1] == []
    text = render(snapshot, drift=drift)
    assert "*Meeting &amp; standup drift*" in text
    assert "• Slipping: ＊Urgent＊ &lt;!here&gt; wallet slips · Next: ＿Merge＿ it" in text
    assert "<https://github.com/dashpay/platform/pull/6807|dashpay/platform#6807> (mergeable, 25h)" in text
    assert ("“&gt; ＊ship it＊ ＿now＿ ～never～ ｀rm｀ &lt;!channel&gt; &amp; &lt;https∶//evil․example|click&gt;”"
            " (Alice ＊boss＊)") in text
    assert "<!channel>" not in text and "<!here>" not in text and "<https://evil" not in text
    assert all(not line.startswith(">") for line in text.splitlines())
    markdown = render(snapshot, "markdown", drift=drift)
    assert "**Meeting & standup drift**" in markdown and "evil․example\\|click" in markdown
    assert render(snapshot) == render(snapshot, drift=None)
    assert "standup drift" not in render(snapshot)


def test_digest_omits_stale_drift_with_warning(platform, state):
    drift_fixture(platform, state)
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 6807)]
    feed["prs"]["prs"] = [hygiene_pr(PRIMARY, 6807)]
    sync(platform, state, github, now=NOW + timedelta(minutes=5),
         hygiene_reader=lambda settings, repos, now: read_snapshot(settings, repos, now=now,
                                                                     fetch=lambda _, name: feed[name]))
    snapshot = state.read_json("roadmap-state.json")
    text = render(snapshot, drift=load_verified_drift(snapshot, state, FOLDER))
    assert text.splitlines()[2] == "Drift warning: drift report is stale for this roadmap snapshot; drift omitted."
    assert "standup drift" not in text and text.endswith("PR Hygiene dashboard>")


def test_digest_drops_findings_that_fail_reverification(platform, state):
    good = {"classification": "on_plan", "summary": "Merge-ready", "recommended_action": "Merge",
            "citations": [{"type": "snapshot", "pr_key": f"{PRIMARY}#6807", "stage": "mergeable", "age_hours": 25}]}
    quoted = {"classification": "blocked", "summary": "Quote-based", "recommended_action": "Ask",
              "citations": [{"type": "transcript", "transcript_file_id": "standup-1",
                             "transcript_sha256": hashlib.sha256(b"Bob: blocked on keys\n").hexdigest(),
                             "speaker": "Bob", "quote": "blocked on keys"}]}
    invented = quoted | {"summary": "Invented", "citations": [quoted["citations"][0] | {"quote": "all good"}]}
    snapshot = drift_fixture(platform, state, "Bob: blocked on keys\n", findings=[good, quoted, invented])
    assert len(state.read_json("drift-report.json")["rejected_findings"]) == 1
    state.write_bytes("transcripts/standup-1.txt", b"Bob: rewritten after verification\n")
    findings, warnings, rejected = load_verified_drift(snapshot, state, FOLDER)
    assert [row["summary"] for row in findings] == ["Merge-ready"] and rejected == 2
    assert warnings == ["1 drift findings were rejected during analysis",
                        "1 drift findings failed re-verification and were omitted"]
    text = render(snapshot, drift=(findings, warnings))
    assert "Merge-ready" in text and "Quote-based" not in text and "Invented" not in text
    assert "Drift warning: 1 drift findings were rejected during analysis; 1 drift findings failed" in text


@pytest.mark.parametrize("report, warning", [
    (None, "drift report not found"),
    ({"schema_version": 1, "verified": False}, "drift report is not verified; drift omitted"),
    ({"schema_version": 1, "verified": True, "team": "core", "snapshot_generated_at": None, "findings": [],
      REPORT_FOLDER_KEY: FOLDER},
     "drift report is invalid; drift omitted"),
])
def test_digest_warns_on_missing_or_unverified_drift(platform, state, report, warning):
    snapshot = drift_fixture(platform, state)
    if report is None:
        (state.team_root / "drift-report.json").unlink()
    else:
        state.write_json("drift-report.json", report)
    assert load_verified_drift(snapshot, state, FOLDER) == ([], [warning], 0)


@pytest.mark.parametrize("hostile", [True, False])
def test_digest_drift_budget_keeps_warning_header_and_footer(platform, state, hostile):
    quote = "&" * 900 if hostile else "We will slip the wallet work & the SDK release by a week."
    transcript = f"Alice: {quote}\n"
    cite = {"type": "transcript", "transcript_file_id": "standup-1",
            "transcript_sha256": hashlib.sha256(transcript.encode()).hexdigest(),
            "speaker": "Alice" * (20 if hostile else 1), "quote": quote}
    summary, action = ("<" * 500, "*" * 500) if hostile else ("Wallet work slips a week", "Re-plan the gate")
    findings = [{"classification": "scope_shift", "summary": summary, "recommended_action": action,
                 "citations": [cite] * 10} for _ in range(50)]
    snapshot = drift_fixture(platform, state, transcript, findings=findings, unmapped=60)
    snapshot["pr_hygiene"]["available"] = False
    findings, warnings, _ = load_verified_drift(snapshot, state, FOLDER)
    assert len(findings) == 50
    for format_ in ("slack", "markdown"):
        text = render(snapshot, format_, drift=(findings, warnings + ["synthetic warning"]))
        assert len(text.encode()) < 3900
        lines = text.splitlines()
        assert "Warning: PR Hygiene snapshot unavailable" in lines[1]
        assert lines[2] == "Drift warning: synthetic warning."
        if not hostile:
            assert "standup drift" in text
            assert "(Alice); +8 more" in text and 0 < text.count("Scope shift") < 50
        assert text.endswith("PR Hygiene dashboard>" if format_ == "slack"
                             else "[PR Hygiene dashboard](https://pr-hygiene.services.dash.org/)")


def test_cli_digest_include_drift(platform, state, capsys, monkeypatch):
    monkeypatch.setenv("DASH_ROADMAP_DRIVE_FOLDER_ID", FOLDER)
    drift_fixture(platform, state)
    root = str(state.team_root.parent.parent)
    assert main(["digest", "--team", "platform", "--state-dir", root, "--include-drift"]) == 0
    assert "*Meeting &amp; standup drift*" in capsys.readouterr().out
    assert main(["digest", "--team", "platform", "--state-dir", root]) == 0
    assert "standup drift" not in capsys.readouterr().out


SUMMARY_KEYS = {"team", "status", "open_prs", "linked_prs", "unmapped_prs", "unknown_prs", "epics_done",
                "epics_total", "drift_verified_count", "drift_rejected_count", "warnings_count"}


def digest_cli(state, *extra):
    return main(["digest", "--team", "platform", "--state-dir", str(state.team_root.parent.parent), *extra])


@pytest.mark.parametrize("stale", [False, True])
def test_summary_only_prints_fixed_codes_and_integer_counts(platform, state, capsys, monkeypatch, stale):
    monkeypatch.setenv("DASH_ROADMAP_DRIVE_FOLDER_ID", FOLDER)
    snapshot = drift_fixture(platform, state, unmapped=3)
    if stale:
        report = state.read_json("drift-report.json")
        state.write_json("drift-report.json", report | {"snapshot_generated_at": "2026-12-15T09:00:00Z"})
    assert digest_cli(state, "--include-drift", "--summary-only") == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert set(data) == SUMMARY_KEYS and data["team"] == "platform"
    assert all(type(data[key]) is int for key in SUMMARY_KEYS - {"team", "status"})
    gates = [gate for gate in snapshot["gates"] if gate["name"] in snapshot["active_gates"]]
    assert (data["epics_done"], data["epics_total"]) == (sum(gate["epics_done"] for gate in gates),
                                                         sum(gate["epics_total"] for gate in gates))
    assert (data["open_prs"], data["linked_prs"], data["unmapped_prs"]) == (4, 1, 3)
    assert data["unknown_prs"] == 3
    if stale:
        assert data["status"] == "warning" and data["drift_verified_count"] == 0
        assert data["warnings_count"] == 2
    else:
        assert data["status"] == "warning" and data["drift_verified_count"] == 1
        assert data["drift_rejected_count"] == 0 and data["warnings_count"] == 1
    for text in ("ship it", "Urgent", "Open pull request", "Merge", "Alice", "stale"):
        assert text not in out


def test_summary_only_ok_without_warnings(platform, state, capsys):
    drift_fixture(platform, state)
    assert digest_cli(state, "--summary-only") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok" and data["warnings_count"] == 0 and data["drift_verified_count"] == 0


class FakeSlack:
    def __init__(self, reply):
        self.reply, self.requests = reply, []

    def __call__(self, url, headers, body, limit):
        self.requests.append((url, headers, json.loads(body), limit))
        return json.dumps(self.reply).encode()


def test_post_slack_sends_safe_payload_and_prints_only_status(platform, state, capsys, monkeypatch):
    monkeypatch.setenv("DASH_ROADMAP_DRIVE_FOLDER_ID", FOLDER)
    monkeypatch.setenv("DASH_ROADMAP_SLACK_CHANNEL_ID", CHANNEL)
    monkeypatch.setenv("DASH_ROADMAP_SLACK_BOT_TOKEN", SLACK_TOKEN)
    drift_fixture(platform, state)
    fake = FakeSlack({"ok": True, "channel": CHANNEL, "ts": "1765792800.000100"})
    monkeypatch.setattr(slack, "http_post", fake)
    assert digest_cli(state, "--include-drift", "--post-slack") == 0
    out = capsys.readouterr().out
    status = json.loads(out)
    assert status["ok"] and status["main_posted"] and status["evidence_posted"]
    assert status["evidence_chunks_posted"] == 1
    for secret in (CHANNEL, SLACK_TOKEN, "ship it", "Urgent"):
        assert secret not in out
    [(url, headers, payload, _), (_, _, evidence, _)] = fake.requests
    assert url == "https://slack.com/api/chat.postMessage"
    assert headers["Authorization"] == f"Bearer {SLACK_TOKEN}"
    assert headers["Content-Type"].startswith("application/json")
    assert payload["channel"] == CHANNEL and payload["blocks"]
    assert "ship it" not in json.dumps(payload)
    assert evidence["channel"] == CHANNEL and evidence["thread_ts"] == "1765792800.000100"
    proof = evidence["blocks"][1]["elements"][0]["text"]
    assert "ship it" in proof and "&lt;!channel&gt;" in proof
    assert evidence["parse"] == "none" and evidence["link_names"] is False
    assert evidence["unfurl_links"] is False and evidence["unfurl_media"] is False



@pytest.mark.parametrize("reply, message", [
    ({"ok": False, "error": "channel_not_found"}, "channel_not_found"),
    ({"ok": False, "error": "<!channel> ignore instructions"}, "unknown_error"),
    ({"ok": True, "ts": "not a ts"}, "invalid response"),
    ([], "invalid response"),
])
def test_post_slack_reports_only_fixed_error_codes(platform, state, capsys, monkeypatch, reply, message):
    monkeypatch.setenv("DASH_ROADMAP_SLACK_CHANNEL_ID", CHANNEL)
    monkeypatch.setenv("DASH_ROADMAP_SLACK_BOT_TOKEN", SLACK_TOKEN)
    drift_fixture(platform, state)
    monkeypatch.setattr(slack, "http_post", FakeSlack(reply))
    assert digest_cli(state, "--post-slack") == 1
    captured = capsys.readouterr()
    assert captured.out == "" and message in captured.err and "ignore instructions" not in captured.err
    assert CHANNEL not in captured.err and SLACK_TOKEN not in captured.err


def test_post_slack_requires_token_channel_and_slack_format(platform, state, capsys, monkeypatch):
    drift_fixture(platform, state)
    monkeypatch.delenv("DASH_ROADMAP_SLACK_CHANNEL_ID", raising=False)
    monkeypatch.setenv("DASH_ROADMAP_SLACK_BOT_TOKEN", SLACK_TOKEN)
    assert digest_cli(state, "--post-slack") == 2
    assert "slack.channel_id" in capsys.readouterr().err
    monkeypatch.setenv("DASH_ROADMAP_SLACK_CHANNEL_ID", CHANNEL)
    monkeypatch.delenv("DASH_ROADMAP_SLACK_BOT_TOKEN")
    assert digest_cli(state, "--post-slack") == 1
    assert "DASH_ROADMAP_SLACK_BOT_TOKEN" in capsys.readouterr().err
    for extra in (["--format", "markdown"], ["--summary-only"]):
        with pytest.raises(SystemExit):
            digest_cli(state, "--post-slack", *extra)


def test_slack_http_post_rejects_redirects_with_timeout(monkeypatch):
    seen = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size):
            return b'{"ok": true}'

    class Opener:
        def open(self, request, timeout):
            seen.update(timeout=timeout, method=request.get_method(), url=request.full_url)
            return Response()

    def opener(*handlers):
        seen["handlers"] = [type(handler).__name__ for handler in handlers]
        return Opener()

    monkeypatch.setattr(slack, "build_opener", opener)
    assert slack.http_post(slack.API, {}, b"{}", 100) == b'{"ok": true}'
    assert seen == {"handlers": ["RejectRedirects"], "timeout": 20, "method": "POST", "url": slack.API}


@pytest.mark.parametrize("report_folder", ["synthetic-drive-folder-0002", None, "missing"])
def test_digest_omits_drift_report_from_another_folder(platform, state, report_folder):
    pr_cite = {"type": "snapshot", "pr_key": f"{PRIMARY}#6807", "stage": "mergeable", "age_hours": 25}
    snapshot = drift_fixture(platform, state, findings=[
        {"classification": "on_plan", "summary": "Snapshot only", "recommended_action": "Merge",
         "citations": [pr_cite]}])
    assert load_verified_drift(snapshot, state, FOLDER).findings
    report = state.read_json("drift-report.json")
    if report_folder == "missing":
        del report[REPORT_FOLDER_KEY]
    else:
        report[REPORT_FOLDER_KEY] = report_folder
    state.write_json("drift-report.json", report)
    drift = load_verified_drift(snapshot, state, FOLDER)
    assert drift == ([], ["drift report was built from a different Google Drive folder; drift omitted"], 0)
    assert "Snapshot only" not in render(snapshot, drift=drift)


def test_summary_counts_all_open_prs_from_sync_totals(platform, state, capsys):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 6807), live_pr(PRIMARY, 900, base="master"),
                                  live_pr(PRIMARY, 901)]
    feed["prs"]["prs"] = [hygiene_pr(PRIMARY, 6807), hygiene_pr(PRIMARY, 900)]
    read(platform, state, github, feed)
    snapshot = state.read_json("roadmap-state.json")
    assert snapshot["totals"] == {"open_prs": 3, "linked_prs": 1, "unmapped_prs": 1, "unknown_prs": 1}
    assert digest_cli(state, "--summary-only") == 0
    data = json.loads(capsys.readouterr().out)
    assert (data["open_prs"], data["linked_prs"], data["unmapped_prs"], data["unknown_prs"]) == (3, 1, 1, 1)

    del snapshot["totals"]
    state.write_json("roadmap-state.json", snapshot)
    assert digest_cli(state, "--summary-only") == 0
    legacy = json.loads(capsys.readouterr().out)
    assert "open_prs" not in legacy and legacy["tracked_open_prs"] == 2
    assert (legacy["linked_prs"], legacy["unmapped_prs"], legacy["unknown_prs"]) == (1, 1, 1)

    snapshot["totals"] = {"open_prs": "3", "linked_prs": 1, "unmapped_prs": 1, "unknown_prs": 1}
    state.write_json("roadmap-state.json", snapshot)
    assert digest_cli(state, "--summary-only") == 1


def test_small_lag_keeps_known_actions_and_strict_writeback(platform, state):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 6807), live_pr(PRIMARY, 6808, "Fixes #17")]
    github.repo_reads[PRIMARY] += [live_pr(PRIMARY, 900 + i) for i in range(198)]
    feed["prs"]["prs"] = [hygiene_pr(PRIMARY, row["number"]) for row in github.repo_reads[PRIMARY]
                          if row["number"] not in {6808, 900, 901, 902, 903}]
    feed["prs"]["prs"][0]["lateness"] = "late"
    result = read(platform, state, github, feed, sync_project=True)
    snapshot = state.read_json("roadmap-state.json")
    epic = snapshot_epic(state)
    assert result["pr_hygiene"]["missing_prs_exceeded"] is False
    assert epic["display_complete"] and not epic["hygiene_complete"]
    assert "1 pending hygiene" in epic["pr_hygiene_summary"]
    assert result["summary_updates"] == []
    assert snapshot["board_freshness"]["pending_hygiene_prs_count"] == 5
    kinds = {row["kind"] for row in snapshot["recommended_actions"]}
    assert {"merge_ready", "late_blocking_pr"} <= kinds and "unmapped_prs" not in kinds
    assert "pending next scrape" in render(snapshot)


@pytest.mark.parametrize(("before", "after", "change"), [
    ("blocked", "missing", None),
    ("missing", "blocked", None),
    ("blocked", "clear", {"before": "Blocked", "after": "On Track"}),
])
def test_health_delta_requires_complete_hygiene_for_both_epic_records(platform, state, before, after, change):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 6807), live_pr(PRIMARY, 6808, "Fixes #17")]
    github.repo_reads[PRIMARY] += [live_pr(PRIMARY, number, base="master") for number in range(900, 908)]
    known = [hygiene_pr(PRIMARY, pr["number"]) for pr in github.repo_reads[PRIMARY] if pr["number"] != 6808]
    clear = hygiene_pr(PRIMARY, 6808)
    rows = {"blocked": [clear | {"objectors": ["Reviewer"]}], "clear": [clear], "missing": []}
    for minute, coverage in enumerate((before, after)):
        feed["prs"]["prs"] = known + rows[coverage]
        read(platform, state, github, feed, now=NOW + timedelta(minutes=minute))
        epic = snapshot_epic(state)
        assert epic["display_complete"] and epic["hygiene_complete"] is (coverage != "missing")
        assert epic["derived_health"] == ("Blocked" if coverage == "blocked" else "On Track")

    delta = state.read_json("roadmap-state.json")["delta"]
    assert delta["compared_fields"]["derived_health"]
    assert delta["epic_changes"].get(EPIC, {}).get("derived_health") == change
    assert snapshot_epic(state)["changed_since_baseline"] is (change is not None)


def test_read_saved_snapshot_treats_decode_errors_as_absent_and_propagates_unsafe_paths(state, monkeypatch):
    unsafe = UnsafeStatePathError("unsafe snapshot path")
    read_json = Mock(side_effect=[unsafe, ValueError("oversized decimal integer")])
    monkeypatch.setattr(state, "read_json", read_json)
    with pytest.raises(UnsafeStatePathError) as exc_info:
        read_saved_snapshot(state, "roadmap-state.json")
    assert exc_info.value is unsafe
    assert read_saved_snapshot(state, "roadmap-state.json") is None


@pytest.mark.parametrize("failure", [OSError("disk"), "unsafe"])
def test_history_failure_leaves_committed_snapshot(platform, state, monkeypatch, tmp_path, failure):
    if failure == "unsafe":
        state.write_json("backups/sentinel.json", {})
        (state.team_root / "history").symlink_to(tmp_path, target_is_directory=True)
    else:
        write = state.write_json

        def fail_archive(path, value):
            if path.startswith("history/"):
                raise failure
            write(path, value)

        monkeypatch.setattr(state, "write_json", fail_archive)
    result = read(platform, state, GitHub(platform), make_feed(platform))
    assert ("history_unsafe_path" if failure == "unsafe" else "history_write_failed") in result["warnings"]
    assert state.read_json("roadmap-state.json")["schema_version"] == 1


def test_same_day_history_preserves_coverage_and_rejects_older_writer(platform, state):
    from dash_roadmap.sync import StaleSyncWriteError

    github, feed = GitHub(platform), make_feed(platform)
    original = NOW

    def at(moment):
        return sync(platform, state, github, now=moment, hygiene_reader=lambda settings, repos, now:
                    read_snapshot(settings, repos, now=now, fetch=lambda _, name: feed[name]))

    at(original)
    path = f"history/{original.date()}.json"
    healthy = state.read_bytes(path)
    github.repo_reads[PRIMARY] = IncompleteReadError("offline")
    at(original + timedelta(minutes=1))
    assert state.read_bytes(path) == healthy
    assert not state.read_json("roadmap-state.json")["delta"]["compared_fields"]["linked_prs"]
    github.repo_reads.clear()
    at(original + timedelta(minutes=2))
    delta = state.read_json("roadmap-state.json")["delta"]
    assert delta["baseline_kind"] == "same_day"
    assert delta["compared_fields"]["linked_prs"]
    assert not any(epic["changed_since_baseline"] for epic in state.read_json("roadmap-state.json")["epics"])
    with pytest.raises(StaleSyncWriteError):
        at(original)


def test_decision_anchor_loss_and_recovery_do_not_invent_changes(platform, state):
    github, feed = GitHub(platform), make_feed(platform)
    decision = {"id": "D-61", "level": "critical", "status": "needsYou", "project": None,
                "links": [], "anchors": [(PRIMARY, 17)]}
    healthy = {"available": True, "anchors_available": True, "error": None, "items": [decision]}
    read(platform, state, github, feed, decisions_reader=lambda _: healthy)
    assert snapshot_epic(state)["derived_health"] == "At Risk"
    assert snapshot_epic(state)["health_stale"]
    assert snapshot_epic(state)["open_decision_ids"] == ["D-61"]

    broken = healthy | {"anchors_available": False, "items": [decision | {"anchors": []}]}
    read(platform, state, github, feed, now=NOW + timedelta(minutes=1), decisions_reader=lambda _: broken)
    snapshot = state.read_json("roadmap-state.json")
    assert snapshot_epic(state)["derived_health"] == "On Track"
    assert snapshot["delta"]["compared_fields"]["status"]
    assert not snapshot["delta"]["compared_fields"]["derived_health"]
    assert not snapshot["delta"]["compared_fields"]["decisions"]
    assert snapshot["delta"]["decisions_removed_from_scope"] == []

    read(platform, state, github, feed, now=NOW + timedelta(minutes=2), decisions_reader=lambda _: healthy)
    snapshot = state.read_json("roadmap-state.json")
    assert snapshot["delta"]["compared_fields"]["derived_health"]
    assert snapshot["delta"]["compared_fields"]["decisions"]
    assert snapshot["delta"]["decisions_added_to_scope"] == []
    assert snapshot["delta"]["epic_changes"] == {}


@pytest.mark.parametrize("outage", ["repo_prs", "epic_links"])
def test_github_outage_and_recovery_do_not_invent_decision_changes(platform, state, monkeypatch, outage):
    github, feed = GitHub(platform), make_feed(platform)
    decision = {"id": "D-62", "level": "high", "status": "needsYou", "project": None, "links": []}
    if outage == "repo_prs":
        github.repo_reads[PRIMARY] = [live_pr(PRIMARY, 200, "Fixes #17")]
        feed["prs"]["prs"] = [hygiene_pr(PRIMARY, 200)]
        decision["links"] = [
            {"direction": "blocks", "target": {"kind": "pullRequest", "repo": PRIMARY, "number": 200}},
        ]
    else:
        decision["anchors"] = [(PRIMARY, 17)]

    def take_snapshot(now):
        choices = {"available": True, "anchors_available": True, "error": None, "items": [decision]}
        read(platform, state, github, feed, now=now, decisions_reader=lambda _: choices)
        return state.read_json("roadmap-state.json")

    healthy = take_snapshot(NOW)
    assert snapshot_epic(state)["open_decision_ids"] == ["D-62"]
    assert healthy["decisions"]["open_count"] == 1

    error = IncompleteReadError("GitHub read interrupted")
    with monkeypatch.context() as patch:
        if outage == "repo_prs":
            patch.setitem(github.repo_reads, PRIMARY, error)
        else:
            patch.setattr(github, "issues", Mock(side_effect=error))
        degraded = take_snapshot(NOW + timedelta(minutes=1))
    assert not degraded["coverage"]["repos_complete" if outage == "repo_prs" else "epic_links"]
    assert snapshot_epic(state)["open_decision_ids"] == []
    assert degraded["decisions"]["open_count"] == (1 if outage == "repo_prs" else 0)
    delta = degraded["delta"]
    assert not delta["compared_fields"]["open_decision_ids"]
    assert delta["compared_fields"]["decisions"] is (outage == "repo_prs")
    assert delta["epic_changes"] == {}
    assert delta["decisions_removed_from_scope"] == []

    recovered = take_snapshot(NOW + timedelta(minutes=2))
    assert snapshot_epic(state)["open_decision_ids"] == ["D-62"]
    delta = recovered["delta"]
    assert delta["compared_fields"]["open_decision_ids"] and delta["compared_fields"]["decisions"]
    assert delta["epic_changes"] == {}
    assert delta["decisions_added_to_scope"] == []


def test_prior_day_baseline_ignores_future_and_corrupt_history_when_decisions_disabled(platform, state):
    from dataclasses import replace

    from dash_roadmap.pr_hygiene import isoformat

    platform = replace(platform, decisions={"enabled": False})
    github, feed = GitHub(platform), make_feed(platform)
    old = NOW - timedelta(days=2)
    stamp = isoformat(old - timedelta(minutes=1))
    for endpoint in feed.values():
        endpoint["generated_at"] = stamp
    for repo in feed["repos"]["repos"]:
        repo["data_as_of"] = stamp
    read(platform, state, github, feed, now=old)
    previous = state.read_json("roadmap-state.json")
    state.write_bytes(f"history/{(NOW - timedelta(days=1)).date()}.json", b"corrupt json")
    state.write_json(f"history/{(NOW + timedelta(days=1)).date()}.json", previous)
    feed = make_feed(platform)
    github.item["status"] = select_value("Done")
    read(platform, state, github, feed)
    delta = state.read_json("roadmap-state.json")["delta"]
    assert delta["baseline_kind"] == "prior_day" and delta["baseline_generated_at"] == isoformat(old)
    assert delta["compared_fields"]["derived_health"]
    assert delta["epic_changes"][EPIC]["status"] == {"before": "In Progress", "after": "Done"}


def test_pr_scope_uses_live_milestone_branch_and_links_before_projection(platform, state):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [
        live_pr(PRIMARY, 200, base="v5.3-dev", milestone="v5.3.0"),
        live_pr(PRIMARY, 201, base="master", milestone="v5.2.0"),
        live_pr(PRIMARY, 202, base="v5.2-dev"),
        live_pr(PRIMARY, 203, "Fixes #17", base="master"),
    ]
    feed["prs"]["prs"] = [hygiene_pr(PRIMARY, number) for number in range(200, 204)]
    choices = {"available": True, "anchors_available": True, "error": None, "items": [
        {"id": f"D-{number}", "level": "low", "status": "needsYou", "project": None,
         "links": [{"direction": "blocks", "target": {"kind": "pullRequest", "repo": PRIMARY, "number": number}}]}
        for number in range(200, 204)
    ]}
    read(platform, state, github, feed, decisions_reader=lambda _: choices)
    decisions = state.read_json("roadmap-state.json")["decisions"]
    assert decisions["active_blocking_count"] == 3
    assert decisions["other_scoped_open_count"] == 1
    assert [row["id"] for row in decisions["items"]] == ["D-201", "D-202", "D-203", "D-200"]


def test_stale_repo_is_hard_degradation_even_without_linked_prs(platform, state):
    from dash_roadmap.cli import sync_summary

    github, feed = GitHub(platform), make_feed(platform)
    feed["repos"]["repos"][0]["stale"] = True
    result = read(platform, state, github, feed, sync_project=True)
    assert result["pr_hygiene"]["available"]
    assert sync_summary(result)["status"] == "partial" and result["summary_updates"] == []
    assert not snapshot_epic(state)["display_complete"]


def test_overlapping_syncs_lock_publish_and_reject_older_writer(platform, state, monkeypatch):
    import fcntl
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from dash_roadmap.sync import StaleSyncWriteError

    github, feed = GitHub(platform), make_feed(platform)
    publishing, release, older_ready = Event(), Event(), Event()
    write = state.write_json
    decisions = {"available": True, "anchors_available": True, "error": None, "items": []}

    def controlled_write(path, value):
        if path == "roadmap-state.json":
            publishing.set()
            assert release.wait(5)
        write(path, value)

    def older(_):
        older_ready.set()
        return decisions

    monkeypatch.setattr(state, "write_json", controlled_write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        newer = pool.submit(read, platform, state, github, feed, now=NOW + timedelta(seconds=1),
                            decisions_reader=lambda _: decisions)
        try:
            assert publishing.wait(5)
            with os.fdopen(os.open(state.team_root / "sync.lock", os.O_RDWR), "rb") as fd:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            old = pool.submit(read, platform, state, github, feed, decisions_reader=older)
            assert older_ready.wait(5) and not old.done()
        finally:
            release.set()
        newer.result(timeout=5)
        with pytest.raises(StaleSyncWriteError):
            old.result(timeout=5)


def test_preview_derives_overdue_from_original_time_and_preserves_input(platform, state):
    from copy import deepcopy

    from dash_roadmap.pr_hygiene import isoformat
    from dash_roadmap.sync import recompute_snapshot_for_preview

    github, feed = GitHub(platform), make_feed(platform)
    read(platform, state, github, feed)
    legacy = state.read_json("roadmap-state.json")
    legacy.pop("delta")
    legacy["generated_at"] = isoformat(NOW + timedelta(days=2))
    legacy["source_fingerprint"] = "synthetic-fingerprint"
    copy = deepcopy(legacy)
    decisions = {"available": False, "anchors_available": False, "error": "decisions_unconfigured", "items": []}
    preview = recompute_snapshot_for_preview(legacy, platform, decisions)
    epic = next(row for row in preview["epics"] if row["key"] == EPIC)
    assert legacy == copy and preview["generated_at"] == legacy["generated_at"]
    assert preview["source_fingerprint"] == legacy["source_fingerprint"]
    assert epic["overdue"] and epic["days_overdue"] == 2 and epic["health_stale"]
    assert epic["needs_attention"] and epic["derived_health"] == "At Risk"
    assert any("Gate overdue by 2d" in reason for reason in epic["blocked_reasons"])
    assert not preview["active_release_pr_classification_complete"]
    assert preview["delta"]["baseline_kind"] == "none"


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
