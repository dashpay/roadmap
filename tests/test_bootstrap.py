
import fcntl
import os
from copy import deepcopy

import pytest

from dash_roadmap.bootstrap import (
    FIELD,
    SELECT,
    apply_fields,
    bootstrap,
    desired_fields,
    field_actions,
    milestone_actions,
    verified_epics,
)
from dash_roadmap.github_client import IncompleteReadError


def option(name, oid):
    return {"name": name, "id": oid, "color": "RED", "description": "Existing description"}


def issue(key, number=1, association="MEMBER"):
    return {"id": f"issue-{number}", "number": number, "repository": {"nameWithOwner": "dashpay/platform"},
            "title": "Existing epic", "body": f"<!-- dash-roadmap-epic: platform/{key} -->",
            "authorAssociation": association}


def draft(item_id="draft-1", *, archived=False, status=None, title="Old draft"):
    return {"id": item_id, "type": "DRAFT_ISSUE", "isArchived": archived, "status": status,
            "project": {"id": "project"}, "content": {"__typename": "DraftIssue", "title": title}}


def item(issue_id):
    return {"id": "board-item", "type": "ISSUE", "isArchived": False, "status": None,
            "gate": None, "summary": None, "health": None,
            "content": {"__typename": "Issue", "id": issue_id}}


class Board:
    def __init__(self, config):
        self.config = config
        self.mutations = []
        self.issue_rows = []
        self.items = []
        self.live = {}
        self.project_fields = []
        self.option_ids_supported = True
        self.concurrent_attachments = {}
        for key, (type_, data_type, names) in desired_fields(config).items():
            self.project_fields.append({"name": config.project_fields[key], "__typename": type_, "id": key,
                                        "dataType": data_type,
                                        "options": [option(name, f"{key}-{i}") for i, name in enumerate(names)]})

    def project(self, org, number):
        return {"id": "project", "org_id": "org"}

    def fields(self, project_id):
        return self.project_fields

    def project_items(self, project_id, names):
        return self.items

    def project_item(self, item_id, names):
        live = self.live.get(item_id)
        return live.pop(0) if isinstance(live, list) else live

    def milestones(self, repo):
        return [{"title": row["milestone"], "state": "open", "number": i, "node_id": f"milestone-{i}",
                 "due_on": f"{row['target_date']}T00:00:00Z" if row["target_date"] else None}
                for i, row in enumerate(self.config.releases.values(), 1)]

    def issues(self, repo):
        return self.issue_rows

    def label(self, repo, name):
        return {"node_id": "label"}

    def find_users(self, logins):
        return {login.casefold(): f"user-{login}" for login in logins}

    def repository(self, repo):
        return {"id": "repo"}

    def issue_types(self, organization_id):
        return [{"name": "Epic", "id": "native-epic", "isEnabled": True}]

    def issue_project_items(self, issue_id):
        return self.concurrent_attachments.get(issue_id, [])

    def supports_option_ids(self):
        return self.option_ids_supported

    def create_issue(self, details):
        self.mutations.append(("createIssue", details))
        return {"id": f"created-{len(self.mutations)}", "number": 2}

    def mutate(self, name, details, selection):
        self.mutations.append((name, details))
        if name == "archiveProjectV2Item":
            return {"item": {"id": details["itemId"], "isArchived": True}}
        return {"item": {"id": "new-item"}}

    def update_item(self, project, item, field, value):
        self.mutations.append(("update", (project, item, field, value)))


@pytest.fixture
def small_platform(platform):
    epic = platform.epics["5.2/pq-identity-keys"]
    platform.epics.clear()
    platform.epics[epic["key"]] = epic
    return platform


def test_dry_run_plans_exact_drafts_and_epics_without_mutations(small_platform, state):
    board = Board(small_platform)
    board.items = [draft(), draft("archived", archived=True), draft("has-status", status={"name": "Todo"})]
    board.project_fields = [field for field in board.project_fields if field["id"] != "pr_hygiene_summary"]
    plan = bootstrap(small_platform, state, board, write_plan="review.json")
    assert board.mutations == []
    assert [row["project_item_id"] for row in plan["archive_candidates"]] == ["draft-1"]
    assert plan["field_actions"] == [{"action": "create", "name": "PR Hygiene Summary",
                                     "data_type": "TEXT", "options": []}]
    assert plan["epic_actions"][0]["action"] == "create_and_attach"
    assert state.read_json("backups/review.json")["archive_item_ids"] == plan["archive_candidates"]


@pytest.mark.parametrize("absolute", [False, True])
def test_archive_dump_cannot_overwrite_reviewed_plan(small_platform, state, absolute):
    board = Board(small_platform)
    epic = issue("5.2/pq-identity-keys")
    board.issue_rows = [epic]
    board.items = [item(epic["id"]), draft("unreviewed")]
    path = "backups/review.json"
    reviewed = {"schema_version": 1, "team": "platform", "project_id": "project", "archive_item_ids": []}
    state.write_json(path, reviewed)
    with pytest.raises(IncompleteReadError, match="different files"):
        bootstrap(small_platform, state, board, apply=True,
                  reviewed_path=state.team_root / path if absolute else path, write_plan="review.json")
    assert state.read_json(path) == reviewed
    assert board.mutations == []


def test_archive_only_reviewed_and_recheck_immediately_before_mutation(small_platform, state):
    board = Board(small_platform)
    epic = issue("5.2/pq-identity-keys")
    board.issue_rows = [epic]
    drafts = [draft(name) for name in ("approved", "changed", "renamed", "other-project", "unreviewed")]
    board.items = [item(epic["id"]), *drafts]
    board.live = {draft_["id"]: draft_ for draft_ in drafts}
    board.live["changed"] = [draft("changed"), draft("changed", status={"name": "Todo"})]
    board.live["renamed"] = draft("renamed", title="New title")
    board.live["other-project"] = draft("other-project") | {"project": {"id": "other"}}
    state.write_json("backups/review.json", {
        "schema_version": 1, "team": "platform", "project_id": "project", "archive_item_ids": [
            {"project_item_id": draft_["id"], "title": draft_["content"]["title"], "status": None}
            for draft_ in drafts[:-1]
        ],
    })
    plan = bootstrap(small_platform, state, board, apply=True, reviewed_path="backups/review.json")
    assert plan["archived_item_ids"] == ["approved"]
    assert len(plan["warnings"]) == 3
    assert board.mutations == [("archiveProjectV2Item", {"projectId": "project", "itemId": "approved"})]


def test_apply_without_review_does_not_archive_or_seed_deliberate_clears(small_platform, state):
    board = Board(small_platform)
    epic = issue("5.2/pq-identity-keys")
    board.issue_rows = [epic]
    board.items = [item(epic["id"]), draft()]
    bootstrap(small_platform, state, board, apply=True)
    assert board.mutations == []


def test_attaching_existing_epic_seeds_only_new_item(small_platform, state):
    board = Board(small_platform)
    epic = issue("5.2/pq-identity-keys")
    board.issue_rows = [epic]
    bootstrap(small_platform, state, board, apply=True)
    assert board.mutations[0][0] == "addProjectV2ItemById"
    assert {values[2] for name, values in board.mutations[1:] if name == "update"} == {
        "status", "health", "release_gate", "issue_type",
    }
    assert all(values[1] == "new-item" for _, values in board.mutations[1:])


def test_detects_concurrently_attached_epic_and_preserves_its_fields(small_platform, state):
    board = Board(small_platform)
    epic = issue("5.2/pq-identity-keys")
    board.issue_rows = [epic]
    board.concurrent_attachments[epic["id"]] = [{"project": {"id": "project"}}]
    plan = bootstrap(small_platform, state, board, apply=True)
    assert "already attached since planning" in plan["warnings"][0]
    assert board.mutations == []


def test_incomplete_epic_membership_aborts_before_field_creation(small_platform, state):
    class IncompleteMembership(Board):
        def issue_project_items(self, issue_id):
            raise IncompleteReadError("Incomplete issue project items")

        def mutate(self, name, details, selection):
            if name == "createProjectV2Field":
                self.project_fields.append(summary)
            return super().mutate(name, details, selection)

    board = IncompleteMembership(small_platform)
    board.issue_rows = [issue("5.2/pq-identity-keys")]
    summary = next(field for field in board.project_fields if field["id"] == "pr_hygiene_summary")
    board.project_fields.remove(summary)
    with pytest.raises(IncompleteReadError, match="Incomplete issue project items"):
        bootstrap(small_platform, state, board, apply=True)
    assert board.mutations == []


def test_locked_lookups_and_creates_use_native_type_when_configured(small_platform, state):
    small_platform.project_fields["github_issue_type_name"] = "Epic"

    class LockedBoard(Board):
        def check_lock(self):
            fd = os.open(state.team_root / "bootstrap.lock", os.O_RDONLY)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)

        def issues(self, repo):
            self.check_lock()
            return []

        def create_issue(self, details):
            self.check_lock()
            return super().create_issue(details)

    board = LockedBoard(small_platform)
    bootstrap(small_platform, state, board, apply=True)
    assert board.mutations[0][1]["issueTypeId"] == "native-epic"
    assert "issue_type" not in [details[2] for name, details in board.mutations if name == "update"]


def test_untrusted_marker_is_ignored_and_duplicate_trusted_markers_abort(small_platform, state):
    board = Board(small_platform)
    key = "5.2/pq-identity-keys"
    board.issue_rows = [issue(key, 8, "CONTRIBUTOR"), issue(key, 9, "OWNER")]
    found, warnings = verified_epics(small_platform, board.issue_rows)
    assert found[key]["number"] == 9 and "#8" in warnings[0]
    board.issue_rows.append(issue(key, 10, "COLLABORATOR"))
    with pytest.raises(IncompleteReadError, match="#9 and #10"):
        bootstrap(small_platform, state, board, apply=True)
    assert board.mutations == []


def test_applies_only_after_complete_initial_reads(small_platform, state):
    class BrokenBoard(Board):
        def issues(self, repo):
            raise IncompleteReadError("missing later page")

    board = BrokenBoard(small_platform)
    with pytest.raises(IncompleteReadError, match="later page"):
        bootstrap(small_platform, state, board, apply=True)
    assert board.mutations == []


@pytest.mark.parametrize("preserve", [True, False])
def test_option_update_refetches_preserves_full_metadata_and_verifies_ids(preserve):
    original = {"id": "field", "__typename": SELECT, "dataType": "SINGLE_SELECT", "name": "Health",
                "options": [option("Current", "old"), option("Added after planning", "concurrent")]}

    class FieldClient:
        reads = 0
        payload = None

        def field(self, field_id):
            assert field_id == "field"
            self.reads += 1
            if self.reads == 1:
                return original
            after = deepcopy(original)
            after["options"].append(option("Missing", "new"))
            if not preserve:
                after["options"][0]["id"] = "changed"
            return after

        def mutate(self, name, details, selection):
            assert name == "updateProjectV2Field" and self.reads == 1
            self.payload = details

    client = FieldClient()
    changes = [{"action": "add_options", "id": "field", "name": "Health",
                "data_type": "SINGLE_SELECT", "options": ["Missing"]}]
    if preserve:
        apply_fields(client, "project", changes)
    else:
        with pytest.raises(IncompleteReadError, match="option IDs"):
            apply_fields(client, "project", changes)
    assert client.reads == 2
    assert client.payload["singleSelectOptions"][:2] == original["options"]


def test_schema_without_id_support_aborts_apply_before_mutating(small_platform, state):
    board = Board(small_platform)
    board.option_ids_supported = False
    board.project_fields[1]["options"] = []
    assert "preserve existing option IDs" in bootstrap(small_platform, state, board)["warnings"][0]
    with pytest.raises(IncompleteReadError, match="Cannot safely update"):
        bootstrap(small_platform, state, board, apply=True)
    assert board.mutations == []


def test_validates_exact_typename_and_native_branch(small_platform):
    board = Board(small_platform)
    fields = {row["name"].lower(): row for row in board.project_fields}
    fields["issue type"].update(__typename=FIELD, dataType="ISSUE_TYPE")
    with pytest.raises(IncompleteReadError, match="Issue type"):
        field_actions(small_platform, fields)
    small_platform.project_fields["github_issue_type_name"] = "Epic"
    assert field_actions(small_platform, fields) == []
    fields["pr hygiene summary"]["dataType"] = "NUMBER"
    with pytest.raises(IncompleteReadError, match="PR Hygiene Summary"):
        field_actions(small_platform, fields)


def test_milestones_match_exact_title_and_preserve_closed_or_existing_dates(platform):
    milestones = {
        "v5.2.0": {"state": "open", "due_on": "2027-01-01T00:00:00Z", "number": 1},
        "v6.0.0": {"state": "closed", "due_on": None, "number": 2},
        "v5.3.0-rc": {"state": "open", "due_on": None, "number": 3},
    }
    assert {action["title"] for action in milestone_actions(platform, milestones, False)} == {
        "v5.3.0", "v7.0.0", "v8.0.0",
    }
    assert milestone_actions(platform, milestones, True)[0]["action"] == "set_due_date"
    assert all(action["title"] != "v6.0.0" for action in milestone_actions(platform, milestones, True))
