import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from dash_roadmap import cli, dev_workflow
from dash_roadmap.github_client import API, GitHubClient

PRIMARY = "dashpay/platform"
SIBLING = "dashpay/grovedb"
EPIC = "5.2/pq-identity-keys"
REVIEW_EPIC = "5.2/pq-addresses"
OTHER_RELEASE = "5.3/native-randomness"


def login(name):
    return {"login": name}


def pr(key, title, author, *, reviewers=(), objectors=()):
    return {"key": f"{PRIMARY}#{key}", "title": title, "author": author, "stage": "review",
            "asks": [{"area": "review", "approvers": list(reviewers)}], "objectors": list(objectors)}


def epic(platform, key, title, number, owners, prs):
    config = platform.epics[key]
    return {"key": key, "title": title, "release": config["release"], "gate": config["gate"],
            "issue_number": number, "issue_url": f"https://github.com/{PRIMARY}/issues/{number}",
            "status": "In Progress", "health": "At Risk", "derived_health": "Blocked", "hygiene_complete": True,
            "owners": owners, "linked_prs": prs, "pr_hygiene_summary": "2 open PRs, 1 late",
            "blocked_reasons": ["Waiting for signature review"]}


@pytest.fixture
def snapshot(platform):
    return {
        "schema_version": 1, "team": "platform", "project_url": platform.project_url,
        "active_release": "5.2", "generated_at": "2026-12-13T15:00:00Z",
        "pr_hygiene": {"available": True, "generated_at": "2026-12-13T15:00:00Z"}, "github_read_errors": {},
        "releases": list(platform.releases.values()),
        "gates": [{**gate, "completion_pct": 50.0, "epics_done": 1, "epics_total": 2}
                  for gate in platform.gates.values()],
        "epics": [
            epic(platform, EPIC, "Identity keys", 42, ["Alice"], [pr(1, "Teammate implementation", "Bob")]),
            epic(platform, REVIEW_EPIC, "Address migration", 43, ["Bob"], [
                pr(2, "Review requested", "Bob", reviewers=["ALICE"]),
                pr(3, "Alice implementation", "alice"),
                pr(4, "Unrelated implementation", "Bob"),
                pr(5, "Alice objected", "Bob", objectors=["alice"]),
            ]),
            epic(platform, OTHER_RELEASE, "Native randomness", 44, ["Bob"], [pr(7, "Randomness tests", "Bob")]),
        ],
        "owners": [
            {"login": name, "owned_epics": keys, "owed_reviews_count": 2, "active_prs": 3, "slot_limit": 3,
             "slot_capped": True}
            for name, keys in [("Alice", [EPIC]), ("Bob", [REVIEW_EPIC, OTHER_RELEASE])]
        ],
        "unmapped_prs": [pr(9, "Alice unmapped", "Alice"), pr(10, "Bob unmapped", "Bob", reviewers=["Alice"])],
    }


class FakeGitHub(GitHubClient):
    """Exercise the real client methods behind a completely local transport."""

    def __init__(self):
        super().__init__()
        self.reads = []
        self.writes = []
        self.milestones_data = [{"title": "v5.2.0", "number": 8}]
        self.labels_data = [self.label_row(f"priority: {level}") for level in ("high", "low", "medium")]
        self.labels_data.append(self.label_row("bug"))
        self.attached_labels = [row for row in self.labels_data if row["name"] != "priority: high"]
        self.pull = {"number": 100, "title": "Adjust activation tests", "body": "Existing context.",
                     "milestone": None, "assignees": [login("Bob")], "node_id": "PR100"}
        self.issue = {"number": 42, "title": "Identity keys", "assignees": [login("Bob")], "node_id": "I42"}
        self.issue["repository_url"] = f"{API}/repos/{PRIMARY}"
        self.sibling_issue = {"number": 42, "title": "Sibling issue", "assignees": [], "node_id": "S42",
                              "repository_url": f"{API}/repos/{SIBLING}"}
        self.assignable = {"alice", "bob"}
        self.marked_issue = {"number": 42, "id": "I42", "repository": {"nameWithOwner": PRIMARY},
                             "body": f"<!-- dash-roadmap-epic: platform/{EPIC} -->", "authorAssociation": "MEMBER"}
        self.project_items_data = [{"id": "unrelated-item", "project": {"id": "other-project"}},
                                   {"id": "item-id", "project": {"id": "project-id"}}]
        self.project_item_data = {"__typename": "ProjectV2Item", "id": "item-id", "type": "ISSUE",
                                  "isArchived": False, "project": {"id": "project-id"},
                                  "content": {"id": "I42", "__typename": "Issue"}}
        self.field_values = {"status": "todo", "health": "on-track"}
        self.sibling_field_values = self.field_values.copy()
        self.field_options = {"status": [("todo", "Todo"), ("in-review", "In review / testing")],
                              "health": [("on-track", "On Track"), ("at-risk", "At Risk")]}
        self.save_project_changes = True
        self.save_assignees = True

    def can_assign(self, repo, assignee):
        self.reads.append(f"repos/{repo}/assignees/{assignee}")
        return assignee.casefold() in self.assignable

    @staticmethod
    def label_row(name):
        return {"name": name, "node_id": f"label/{name}"}

    @staticmethod
    def page(rows):
        return {"nodes": rows, "totalCount": len(rows), "pageInfo": {"hasNextPage": False, "endCursor": None}}

    def request(self, method, url, body=None):
        path = urlsplit(url).path.lstrip("/")
        if path == "graphql":
            assert method == "POST"
            query, variables = body["query"].strip(), body["variables"]
            if query.startswith("mutation"):
                assert self.allow_writes, "Unexpected GraphQL mutation during dry run"
                return {"data": self.graphql_mutation(query, variables["input"])}, []
            self.reads.append(query)
            return {"data": self.graphql_read(query, variables)}, []

        if method == "GET":
            self.reads.append(path)
            if path.endswith("/pulls/100"):
                return self.pull.copy(), []
            if path == f"repos/{PRIMARY}/issues/42":
                return self.issue.copy(), []
            if path == f"repos/{SIBLING}/issues/42":
                return self.sibling_issue.copy(), []
            if path.endswith("/milestones"):
                assert path == f"repos/{PRIMARY}/milestones"
                return self.milestones_data, []
            if path.endswith("/issues/100/labels"):
                return list(self.attached_labels), []
            if path.endswith("/labels"):
                return self.labels_data, []
            assert path == "user"
            return login("Alice"), []

        assert self.allow_writes, "Unexpected REST mutation during dry run"
        self.writes.append((method, path, body))
        if path.endswith("/pulls/100") and method == "PATCH":
            self.pull.update(body)
            return self.pull.copy(), []
        if path == f"repos/{PRIMARY}/issues/100" and method == "PATCH":
            assert body == {"milestone": 8}
            self.pull["milestone"] = self.milestones_data[0]
            return self.pull.copy(), []
        assert path.endswith("/assignees") and method == "POST"
        if path == f"repos/{SIBLING}/issues/42/assignees":
            subject = self.sibling_issue
        else:
            subject = self.issue if path.endswith("/42/assignees") else self.pull
        if self.save_assignees:
            subject["assignees"].extend(login(name) for name in body["assignees"])
        return subject.copy(), []

    def graphql_read(self, query, variables):
        if "issues(first:" in query:
            assert variables["org"] == "dashpay" and variables["name"] == "platform"
            return {"repository": {"issues": self.page([self.marked_issue])}}
        if "projectV2(number:" in query:
            assert variables == {"org": "dashpay", "number": 3}
            return {"organization": {"id": "org-id", "projectV2": {"id": "project-id"}}}
        if "projectItems(first:" in query:
            if variables["id"] == "S42":
                return {"node": {"projectItems": self.page([{"id": "sibling-item", "project": {"id": "project-id"}}])}}
            assert variables["id"] == "I42"
            return {"node": {"projectItems": self.page(self.project_items_data)}}
        if "fields(first:" in query:
            assert variables["id"] == "project-id"
            return {"node": {"fields": self.page([
                {"id": alias, "name": alias.title(), "__typename": "ProjectV2SingleSelectField",
                 "dataType": "SINGLE_SELECT", "options": [
                    {"id": key, "name": title, "color": "GRAY", "description": ""} for key, title in entries]}
                for alias, entries in self.field_options.items()
            ])}}
        assert "... on ProjectV2Item" in query and variables["id"] in {"item-id", "sibling-item"}
        item = self.project_item_data
        values = self.field_values
        if variables["id"] == "sibling-item":
            item = {**item, "id": "sibling-item", "content": {"id": "S42", "__typename": "Issue"}}
            values = self.sibling_field_values
        return {"node": {**item, **{
            alias: {"__typename": "ProjectV2ItemFieldSingleSelectValue", "optionId": value}
            for alias, value in values.items() if f"{alias}: fieldValueByName" in query
        }}}

    def graphql_mutation(self, query, variables):
        action = query.split("{", 1)[1].split("(", 1)[0].strip()
        self.writes.append((action, variables))
        if action == "updateProjectV2ItemFieldValue":
            assert variables["projectId"] == "project-id" and variables["itemId"] in {"item-id", "sibling-item"}
            if self.save_project_changes:
                values = self.sibling_field_values if variables["itemId"] == "sibling-item" else self.field_values
                values[variables["fieldId"]] = variables["value"]["singleSelectOptionId"]
            return {action: {"projectV2Item": {"id": variables["itemId"]}}}
        assert variables["labelableId"] == self.pull["node_id"]
        ids = set(variables["labelIds"])
        if action == "addLabelsToLabelable":
            self.attached_labels += [row for row in self.labels_data if row["node_id"] in ids]
        else:
            assert action == "removeLabelsFromLabelable"
            self.attached_labels = [row for row in self.attached_labels if row["node_id"] not in ids]
        return {action: {"clientMutationId": None}}


@pytest.fixture(autouse=True)
def forbid_live_transport(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("Developer workflow tests must never contact GitHub")

    monkeypatch.setattr(GitHubClient, "request", fail)


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()

    def client(*, allow_writes=False):
        fake.allow_writes = allow_writes
        return fake

    monkeypatch.setattr(cli, "GitHubClient", client)
    return fake


@pytest.fixture
def invoke(capsys, state):
    def run(command, *args):
        code = cli.main([command, "--team", "platform", "--state-dir", str(state.team_root.parents[1]), *args])
        output = capsys.readouterr()
        return code, output.out, output.err

    return run


def success(result):
    code, out, err = result
    assert (code, err) == (0, "")
    return json.loads(out)


def test_show_text_from_another_git_checkout(invoke, state, snapshot, monkeypatch, tmp_path):
    state.write_json("roadmap-state.json", snapshot)
    caller = tmp_path / "other-checkout"
    (caller / ".git").mkdir(parents=True)
    monkeypatch.chdir(caller)
    code, out, err = invoke("show")
    assert (code, err) == (0, "")
    assert "Release gates" in out and "1/2 done (50.0%)" in out and "Target 202" in out
    assert f"{EPIC} Identity keys" in out and "In Progress | Health: At Risk" in out
    assert "2 open PRs, 1 late" in out and "Blocker: Waiting for signature review" in out
    assert "Review requested" in out and "Review: ALICE" in out
    assert "2 reviews owed | 3/3 PR slots (capped)" in out and "Alice unmapped" in out


@pytest.mark.parametrize(("filters", "keys", "releases"), [
    ([], [EPIC, REVIEW_EPIC, OTHER_RELEASE], {"5.2", "5.3", "6.0", "7.0", "8.0"}),
    (["--release", "5.3"], [OTHER_RELEASE], {"5.3"}),
    (["--epic", REVIEW_EPIC], [REVIEW_EPIC], {"5.2"}),
    (["--release", "5.3", "--epic", EPIC], [], set()),
])
def test_show_json_filters(invoke, state, snapshot, filters, keys, releases):
    state.write_json("roadmap-state.json", snapshot)
    view = success(invoke("show", "--format", "json", *filters))
    assert [epic["key"] for epic in view["epics"]] == keys
    assert {release["id"] for release in view["releases"]} == releases
    assert {gate["release"] for gate in view["gates"]} == releases
    if filters == ["--epic", REVIEW_EPIC]:
        assert {gate["name"] for gate in view["gates"]} == {view["epics"][0]["gate"]}
        assert [owner["login"] for owner in view["owners"]] == ["Bob"]


@pytest.mark.parametrize("filters", [["--owner", "aLiCe"], ["--mine", "--release", "5.2"]])
def test_show_owner_and_mine(invoke, github, state, snapshot, filters):
    state.write_json("roadmap-state.json", snapshot)
    view = success(invoke("show", "--format", "json", *filters))
    assert view["filters"]["owner"].casefold() == "alice"
    assert [epic["key"] for epic in view["epics"]] == [EPIC, REVIEW_EPIC]
    assert not view["epics"][0]["linked_prs"]
    assert [pr["title"] for pr in view["epics"][1]["linked_prs"]] == [
        "Review requested", "Alice implementation", "Alice objected"]
    assert [owner["login"] for owner in view["owners"]] == ["Alice"]
    assert [pr["title"] for pr in view["unmapped_prs"]] == ["Alice unmapped"]
    assert github.reads == (["user"] if "--mine" in filters else []) and not github.writes


def test_show_missing_state(invoke):
    code, out, err = invoke("show")
    assert (code, out) == (1, "") and "--refresh" in err


@pytest.mark.parametrize("over_limit", [False, True])
def test_show_snapshot_age(platform, state, snapshot, over_limit):
    state.write_json("roadmap-state.json", snapshot)
    generated = datetime.fromisoformat(snapshot["generated_at"]).astimezone(UTC)
    now = generated + timedelta(hours=platform.pr_hygiene["max_snapshot_age_hours"], seconds=int(over_limit))
    args = SimpleNamespace(mine=False, owner=None, release=None, epic=None, format="json")
    view = dev_workflow.show(platform, state, GitHubClient(), args, now=now)
    assert view["stale"] is over_limit
    assert any("--refresh" in warning for warning in view["warnings"]) is over_limit
    args.format = "text"
    out = dev_workflow.show(platform, state, GitHubClient(), args, now=now)
    assert ("stale" in out and "--refresh" in out) is over_limit


@pytest.mark.parametrize(("filter_arg", "value", "message"), [
    ("--release", "unknown", "Unknown release"),
    ("--epic", "5.2/unknown", "Unknown epic"),
])
def test_show_rejects_unknown_filters_before_refresh(invoke, monkeypatch, filter_arg, value, message):
    def unexpected_sync(*args, **kwargs):
        pytest.fail("Unknown filters must be rejected before sync")

    monkeypatch.setattr(cli, "sync", unexpected_sync)
    code, out, err = invoke("show", filter_arg, value, "--refresh")
    assert (code, out) == (1, "") and message in err and value in err


def test_show_marks_progress_unavailable_when_project_read_failed(invoke, state, snapshot):
    snapshot["github_read_errors"] = {"project": "Project read incomplete"}
    snapshot["pr_hygiene"]["error"] = "PR Hygiene read incomplete"
    state.write_json("roadmap-state.json", snapshot)
    code, out, err = invoke("show")
    assert (code, err) == (0, "")
    assert "Progress unavailable" in out and "1/2 done" not in out
    assert "Project read incomplete" in out and "PR Hygiene read incomplete" in out
    assert success(invoke("show", "--format", "json"))["progress_available"] is False


@pytest.mark.parametrize("partial", [False, True])
def test_show_refresh_uses_readonly_sync_and_reports_partial(invoke, state, snapshot, monkeypatch, partial):
    if partial:
        snapshot["github_read_errors"] = {PRIMARY: "Read incomplete"}

    def refresh(config, destination, client, **kwargs):
        assert config.team == "platform" and destination.team_root == state.team_root
        assert not client.allow_writes and kwargs == {}
        destination.write_json("roadmap-state.json", snapshot)
        return {"team": "platform", "epics": 3, "open_prs": 8, "linked_prs": 6, "unmapped_prs": 2,
                "unknown_prs": 0, "github_read_errors": snapshot["github_read_errors"],
                "pr_hygiene": snapshot["pr_hygiene"]}

    monkeypatch.setattr(cli, "sync", refresh)
    code, out, err = invoke("show", "--refresh")
    assert (code, err) == (3 if partial else 0, "")
    assert "Identity keys" in out
    assert ("Read incomplete" in out) == partial


def test_link_pr_dry_run_apply_and_repeat(invoke, github, state, snapshot):
    state.write_json("roadmap-state.json", snapshot)
    flags = ["--pr", "100", "--epic", EPIC, "--priority", "high", "--assign", "@me"]
    plan = success(invoke("link-pr", *flags))
    assert plan == {"team": "platform", "mode": "dry-run", "repo": PRIMARY, "pr": 100,
                    "title": github.pull["title"], "epic": EPIC, "epic_issue": 42,
                    "existing_roadmap_trailers": [], "warnings": [], "changes": [
                        {"action": "append_pr_body", "lines": [f"Roadmap: {EPIC}", "Part of #42"]},
                        {"action": "set_milestone", "title": "v5.2.0", "number": 8, "previous_milestone": None},
                        {"action": "add_label", "name": "priority: high"},
                        {"action": "remove_labels", "names": ["priority: low", "priority: medium"]},
                        {"action": "add_assignee", "login": "Alice"},
                    ]}
    assert not github.writes and not any("issues(first:" in query for query in github.reads)
    assert f"repos/{PRIMARY}/assignees/Alice" in github.reads
    assert success(invoke("link-pr", *flags, "--apply")) == {**plan, "mode": "apply"}
    assert github.pull["body"] == f"Existing context.\n\nRoadmap: {EPIC}\nPart of #42"
    assert github.pull["milestone"] == {"title": "v5.2.0", "number": 8}
    assert {row["name"] for row in github.attached_labels} == {"priority: high", "bug"}
    assert github.pull["assignees"] == [login("Bob"), login("Alice")]
    assert len(github.writes) == 5
    assert success(invoke("link-pr", *flags, "--apply"))["changes"] == []
    assert len(github.writes) == 5


@pytest.mark.parametrize(("existing", "append"), [
    ("Refs #42", ["Roadmap"]),
    ("Refs dashpay/other#42", ["Roadmap", "Part of #42"]),
    ("Part of DASHPAY/PLATFORM#42", ["Roadmap"]),
    ("See https://github.com/dashpay/platform/issues/42", ["Roadmap"]),
    (f"Roadmap: {EPIC}\r\n", ["Part of #42"]),
    (f"roadmap: {EPIC.upper()}", ["Part of #42"]),
    (f"Roadmap:    {EPIC}   ", ["Part of #42"]),
    (f" \tRoadmap:\t{EPIC}", ["Part of #42"]),
    (f"Roadmap: {EPIC}-different\nRefs #420", ["Roadmap", "Part of #42"]),
])
def test_link_pr_preserves_existing_references(invoke, github, existing, append):
    github.pull["body"] = existing
    plan = success(invoke("link-pr", "--pr", "100", "--epic", EPIC))
    assert plan["changes"][0]["lines"] == [f"Roadmap: {EPIC}" if line == "Roadmap" else line for line in append]
    assert not github.writes


def test_link_pr_cross_repo_and_live_epic_lookup(invoke, github):
    github.pull["body"] = "Part of #42"
    result = success(invoke("link-pr", "--pr", "100", "--epic", EPIC, "--repo", "DashPay/GroveDB", "--apply"))
    assert result["repo"] == SIBLING and result["epic_issue"] == 42
    assert result["changes"] == [{"action": "append_pr_body", "lines": [f"Roadmap: {EPIC}", f"Part of {PRIMARY}#42"]}]
    assert any("issues(first:" in query for query in github.reads)
    assert not any(path.endswith("/milestones") for path in github.reads)
    assert [write[:2] for write in github.writes] == [("PATCH", f"repos/{SIBLING}/pulls/100")]


def test_link_pr_plan_shows_conflicting_trailer_and_previous_milestone(invoke, github):
    github.pull["body"] = f"roadmap: {OTHER_RELEASE.upper()}\nRoadmap: {EPIC}"
    github.pull["milestone"] = {"title": "v5.3.0", "number": 9, "state": "open"}
    plan = success(invoke("link-pr", "--pr", "100", "--epic", EPIC))
    assert plan["existing_roadmap_trailers"] == [EPIC, OTHER_RELEASE]
    assert any(OTHER_RELEASE in warning for warning in plan["warnings"])
    change = next(change for change in plan["changes"] if change["action"] == "set_milestone")
    assert change["previous_milestone"] == {"title": "v5.3.0", "number": 9}
    assert not github.writes


@pytest.mark.parametrize(("command", "flags"), [
    ("link-pr", ["--pr", "100", "--epic", EPIC]),
    ("move", ["--issue", "42", "--status", "In review / testing"]),
])
@pytest.mark.parametrize("apply", [False, True])
def test_unassignable_login_is_rejected_before_writes(invoke, github, command, flags, apply):
    code, out, err = invoke(command, *flags, "--assign", "Unknown", *(["--apply"] if apply else []))
    assert (code, out) == (1, "") and "cannot be assigned" in err
    assert f"repos/{PRIMARY}/assignees/Unknown" in github.reads
    assert not github.writes


def test_link_pr_without_trusted_epic_issue_still_links_trailer(invoke, github):
    github.marked_issue["authorAssociation"] = "CONTRIBUTOR"
    result = success(invoke("link-pr", "--pr", "100", "--epic", EPIC, "--repo", SIBLING))
    assert result["epic_issue"] is None
    assert result["changes"] == [{"action": "append_pr_body", "lines": [f"Roadmap: {EPIC}"]}]
    assert not github.writes


@pytest.mark.parametrize(("epic_key", "extra", "message"), [
    ("5.2/unknown", [], "Unknown epic"),
    (EPIC, ["--repo", "someone/irrelevant"], "outside the roadmap team"),
    (EPIC, ["--priority", "critical"], "priority: critical"),
])
def test_link_pr_rejects_invalid_inputs_before_writing(invoke, github, epic_key, extra, message):
    code, out, err = invoke("link-pr", "--pr", "100", "--epic", epic_key, "--apply", *extra)
    assert code != 0 and out == "" and message in err
    assert not github.writes


def test_link_pr_requires_the_release_milestone_before_writing(invoke, github):
    github.milestones_data = []
    code, out, err = invoke("link-pr", "--pr", "100", "--epic", EPIC, "--apply")
    assert (code, out) == (1, "") and "Release milestone 'v5.2.0' was not found" in err
    assert not github.writes


@pytest.mark.parametrize("target", [["--epic", EPIC], ["--issue", "42"]])
def test_move_dry_run_apply_and_repeat(invoke, github, target):
    flags = [*target, "--status", "in REVIEW / testing", "--health", "at risk", "--assign", "@me"]
    plan = success(invoke("move", *flags))
    assert plan["mode"] == "dry-run" and plan["issue"] == 42 and plan["project_item_id"] == "item-id"
    assert plan["changes"] == [
        {"action": "set_project_field", "field": "Status", "field_id": "status",
         "option": "In review / testing", "option_id": "in-review"},
        {"action": "set_project_field", "field": "Health", "field_id": "health",
         "option": "At Risk", "option_id": "at-risk"},
        {"action": "add_assignee", "login": "Alice"},
    ]
    assert not github.writes and "user" in github.reads
    assert any("issues(first:" in query for query in github.reads) == (target[0] == "--epic")
    assert success(invoke("move", *flags, "--apply")) == {**plan, "mode": "apply"}
    assert github.field_values == {"status": "in-review", "health": "at-risk"}
    assert github.issue["assignees"] == [login("Bob"), login("Alice")]
    assert len(github.writes) == 3
    assert success(invoke("move", *flags, "--apply"))["changes"] == []
    assert len(github.writes) == 3


@pytest.mark.parametrize(("args", "message"), [
    (["--status", "Invalid"], "Valid options: Todo, In review / testing"),
    (["--status", "In review / testing", "--health", "Invalid"], "Valid options: On Track, At Risk"),
    ([], "move requires at least one of --status, --health, or --assign"),
])
def test_move_rejects_invalid_request_before_writing(invoke, github, args, message):
    code, out, err = invoke("move", "--issue", "42", "--apply", *args)
    assert (code, out) == (1, "") and message in err
    assert not github.writes
    if not args:
        assert not github.reads


def test_move_assign_only_checks_issue_project_membership(invoke, github):
    result = success(invoke("move", "--issue", "42", "--assign", "Alice", "--apply"))
    assert result["changes"] == [{"action": "add_assignee", "login": "Alice"}]
    assert github.writes == [("POST", f"repos/{PRIMARY}/issues/42/assignees", {"assignees": ["Alice"]})]
    assert not any("fields(first:" in query for query in github.reads)


def test_move_sibling_issue_does_not_collide_with_primary_issue(invoke, github):
    flags = ["--issue", "42", "--repo", "DashPay/GroveDB", "--status", "In review / testing", "--assign", "@me"]
    plan = success(invoke("move", *flags))
    assert (plan["repo"], plan["issue"], plan["title"], plan["project_item_id"]) == (
        SIBLING, 42, "Sibling issue", "sibling-item")
    assert f"repos/{SIBLING}/assignees/Alice" in github.reads and not github.writes
    applied = success(invoke("move", *flags, "--apply"))
    assert applied == {**plan, "mode": "apply"}
    assert github.writes == [
        ("updateProjectV2ItemFieldValue", {"projectId": "project-id", "itemId": "sibling-item",
                                           "fieldId": "status", "value": {"singleSelectOptionId": "in-review"}}),
        ("POST", f"repos/{SIBLING}/issues/42/assignees", {"assignees": ["Alice"]}),
    ]
    assert github.field_values["status"] == "todo" and github.sibling_field_values["status"] == "in-review"
    assert github.issue["assignees"] == [login("Bob")]


@pytest.mark.parametrize(("target", "repo", "message"), [
    (["--epic", EPIC], PRIMARY, "--repo requires --issue"),
    (["--issue", "42"], "someone/irrelevant", "outside the roadmap team"),
])
def test_move_rejects_incompatible_repo(invoke, github, target, repo, message):
    code, out, err = invoke("move", *target, "--repo", repo, "--assign", "@me", "--apply")
    assert code != 0 and out == "" and message in err
    assert not github.reads and not github.writes


def test_move_rejects_issue_from_another_repository(invoke, github):
    github.issue["repository_url"] = github.sibling_issue["repository_url"]
    code, out, err = invoke("move", "--issue", "42", "--assign", "@me", "--apply")
    assert (code, out) == (1, "") and f"Expected issue {PRIMARY}#42" in err
    assert not github.writes


@pytest.mark.parametrize(("invalid", "message"), [
    ("archived", "Expected an active Project item"),
    ("unattached", "Expected one item"),
    ("pr", "Expected issue"),
    ("untrusted", "No trusted issue marker"),
])
def test_move_rejects_unverified_targets(invoke, github, invalid, message):
    target = ["--issue", "42"]
    if invalid == "archived":
        github.project_item_data["isArchived"] = True
    elif invalid == "unattached":
        github.project_items_data.pop()
    elif invalid == "pr":
        github.issue["pull_request"] = {}
    else:
        github.marked_issue["authorAssociation"] = "CONTRIBUTOR"
        target = ["--epic", EPIC]
    code, out, err = invoke("move", *target, "--status", "In review / testing", "--apply")
    assert (code, out) == (1, "") and message in err
    assert not github.writes


def test_move_reports_project_readback_failure_before_assigning(invoke, github):
    github.save_project_changes = False
    code, out, err = invoke("move", "--issue", "42", "--status", "In review / testing", "--assign", "@me", "--apply")
    assert (code, out) == (1, "") and "GitHub did not set Status" in err
    assert [write[0] for write in github.writes] == ["updateProjectV2ItemFieldValue"]


def test_move_reports_ignored_assignee(invoke, github):
    github.save_assignees = False
    code, out, err = invoke("move", "--issue", "42", "--assign", "@me", "--apply")
    assert (code, out) == (1, "") and "GitHub did not assign Alice" in err


@pytest.mark.parametrize("args", [
    ["show", "--refresh"],
    ["link-pr", "--pr", "100", "--epic", EPIC, "--apply"],
    ["move", "--issue", "42", "--status", "Todo", "--apply"],
    ["move", "--help"],
])
def test_developer_commands_refused_before_any_state_or_github_access(invoke, monkeypatch, args):
    def fail(*args, **kwargs):
        pytest.fail("Bot-safe developer invocation reached state or GitHub")

    monkeypatch.setattr(cli, "StateGuard", fail)
    monkeypatch.setattr(cli, "GitHubClient", fail)
    code, out, err = invoke(*args, "--bot-safe")
    assert (code, json.loads(out), err) == (2, {"ok": False, "error_code": "bot_safe_command_refused"}, "")


@pytest.mark.parametrize("args", [["show"], ["link-pr", "--pr", "100", "--epic", EPIC],
                                  ["move", "--issue", "42", "--status", "Todo"]])
def test_developer_commands_do_not_accept_abbreviated_bot_safe(invoke, capsys, args):
    with pytest.raises(SystemExit) as exc:
        invoke(*args, "--bot")
    assert exc.value.code == 2
    out, err = capsys.readouterr()
    assert out == "" and "unrecognized arguments: --bot" in err
