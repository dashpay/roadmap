
from unittest.mock import Mock

import pytest
from test_pr_hygiene import EXPIRED, NOW, make_feed

from dash_roadmap.bootstrap import FIELD
from dash_roadmap.digest import render
from dash_roadmap.github_client import IncompleteReadError
from dash_roadmap.pr_hygiene import read_snapshot
from dash_roadmap.sync import epic_keys, sync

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


def read(platform, state, github, feed, **options):
    def reader(settings, repos, now):
        return read_snapshot(settings, repos, now=now, fetch=lambda _, name: feed[name])
    return sync(platform, state, github, hygiene_reader=reader, now=NOW, **options)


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
    assert snapshot["pr_hygiene"]["available"] and snapshot["recommended_actions"][0]["kind"] == "merge_ready"
    assert len(snapshot["gates"]) == 9 and len(snapshot["epics"]) == 18
    owner = next(row for row in snapshot["owners"] if row["login"] == "QuantumExplorer")
    assert owner["owed_reviews_count"] == owner["active_prs"] == owner["late_prs_count"] == 0
    assert owner["slot_limit"] == 5 and owner["slot_capped"] is False and owner["hygiene_available"]
    assert snapshot["active_gates"] == platform.active_gates
    report = read(platform, state, github, feed, sync_project=True, apply=True)
    assert report["applied_summaries"] == [EPIC]
    github.write.assert_called_once_with("project", "item", "summary", {"text": plan["value"]})
    assert read(platform, state, github, feed, sync_project=True, apply=True)["summary_updates"] == []


def test_missing_pr_only_invalidates_its_authors_lateness(platform, state):
    github, feed = GitHub(platform), make_feed(platform)
    unseen_pr = live_pr(PRIMARY, 6807)
    known_pr = live_pr(PRIMARY, 300) | {"author": {"login": "shumkov"}}
    github.repo_reads[PRIMARY] = [unseen_pr, known_pr]
    feed["prs"]["prs"] = [hygiene_pr(PRIMARY, 300) | {"lateness": "late"}]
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
def test_unmapped_recommendation_depends_on_github_not_hygiene(platform, state, incomplete_github):
    github, feed = GitHub(platform), make_feed(platform)
    github.repo_reads[PRIMARY] = [live_pr(PRIMARY, number) for number in range(200, 205)]
    feed["people"]["generated_at"] = EXPIRED
    if incomplete_github:
        github.repo_reads[OTHER] = IncompleteReadError("missing nested PR page")
    read(platform, state, github, feed)
    actions = state.read_json("roadmap-state.json")["recommended_actions"]
    unmapped = [action for action in actions if action["kind"] == "unmapped_prs"]
    if incomplete_github:
        assert unmapped == []
    else:
        assert len(unmapped) == 1 and len(unmapped[0]["pr_keys"]) == 5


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
        live_pr(PRIMARY, 200) | {"title": "&" * 1000},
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
