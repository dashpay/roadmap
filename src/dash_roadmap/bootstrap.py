
"""Plan and apply the canonical Project, milestone, and epic setup."""

import re

from .config import HEALTH, STATUSES
from .github_client import IncompleteReadError, key_from_node, require, scope

MARKER = re.compile(r"<!--\s*dash-roadmap-epic:\s*([a-z0-9-]+)/([a-z0-9._/-]+)\s*-->")
SELECT = "ProjectV2SingleSelectField"
FIELD = "ProjectV2Field"
OPTION_KEYS = ("id", "name", "color", "description")


def verified_epics(config, issues):
    epics, warnings = {}, []
    for issue in issues:
        repo, number = key_from_node(issue)
        require(isinstance(issue.get("body"), str) and isinstance(issue.get("authorAssociation"), str),
                f"Incomplete trusted marker read for {repo}#{number}")
        matches = sorted({key for team, key in MARKER.findall(issue["body"])
                          if team == config.team and key in config.epics})
        if not matches:
            continue
        if issue["authorAssociation"] not in config.github["trusted_author_associations"]:
            warnings.extend(f"Ignoring untrusted epic marker {key} on {repo}#{number}" for key in matches)
            continue
        require(repo == config.github["primary_repo"] and len(matches) == 1,
                f"Unexpected repository or multiple canonical epic keys on {repo}#{number}")
        key = matches[0]
        if key in epics:
            raise IncompleteReadError(f"Duplicate trusted epic marker {key}: "
                                      f"#{epics[key]['number']} and #{number}")
        epics[key] = issue
    return epics, sorted(warnings)


def named_fields(rows):
    fields = {}
    for field in rows:
        require(isinstance(field.get("name"), str), "Project field name is missing")
        name = field["name"].casefold()
        require(name not in fields, f"Duplicate Project field: {field['name']}")
        fields[name] = field
    return fields


def options(field):
    rows = field.get("options")
    require(isinstance(rows, list), f"Missing options for {field.get('name')}")
    ids, names = set(), {}
    for option in rows:
        require(isinstance(option, dict) and all(isinstance(option.get(key), str) for key in OPTION_KEYS),
                f"Incomplete option data for {field.get('name')}")
        require(option["id"] and option["id"] not in ids and option["name"] not in names,
                f"Duplicate option for {field.get('name')}")
        ids.add(option["id"])
        names[option["name"]] = option
    return names


def desired_fields(config):
    select = {
        "release_gate": list(config.gates),
        "health": list(HEALTH),
        "status": [name for category in STATUSES for name in config.status_mapping[category]],
    }
    result = {key: (SELECT, "SINGLE_SELECT", names) for key, names in select.items()}
    result["pr_hygiene_summary"] = (FIELD, "TEXT", [])
    result["issue_type"] = (
        (FIELD, "ISSUE_TYPE", []) if config.project_fields["github_issue_type_name"]
        else (SELECT, "SINGLE_SELECT", [config.project_fields["issue_type_epic_option"]])
    )
    return result


def check_field(field, kind, data_type, name):
    require(field is not None and field.get("__typename") == kind and field.get("dataType") == data_type
            and field.get("name", "").casefold() == name.casefold(),
            f"Project field {name!r} must be {kind} ({data_type})")


def field_actions(config, fields):
    actions = []
    for alias, (kind, data_type, desired) in desired_fields(config).items():
        name = config.project_fields[alias]
        field = fields.get(name.casefold())
        if field is None:
            require(data_type != "ISSUE_TYPE", f"Native Project issue type field {name!r} is missing")
            actions.append({"action": "create", "name": name, "data_type": data_type, "options": desired})
            continue
        check_field(field, kind, data_type, name)
        if kind == SELECT:
            missing = [option for option in desired if option not in options(field)]
            if missing:
                actions.append({"action": "add_options", "name": name, "data_type": data_type,
                                "id": field["id"], "options": missing})
    return actions


def actual_name(fields, configured):
    return fields.get(configured.casefold(), {}).get("name", configured)


def project_issue_items(items):
    attached = {}
    for item in items:
        require(type(item.get("isArchived")) is bool and "content" in item,
                "Incomplete Project item read")
        content = item["content"]
        if content and content["__typename"] == "Issue":
            issue_id = content["id"]
            require(issue_id not in attached, "Issue is attached to the Project more than once")
            attached[issue_id] = item
    return attached


def archive_candidate(item):
    if item is None:
        return False
    require(type(item.get("isArchived")) is bool and "type" in item
            and "content" in item and "status" in item, "Incomplete archive item read")
    if item["isArchived"] or item["type"] != "DRAFT_ISSUE":
        return False
    content = scope(item, "content")
    require(content.get("__typename") == "DraftIssue" and isinstance(content.get("title"), str),
            "Missing draft issue content")
    return item["status"] is None


def new_option(name):
    return {"name": name, "color": "GRAY", "description": ""}


def apply_fields(client, project_id, actions):
    for action in actions:
        name, data_type = action["name"], action["data_type"]
        if action["action"] == "create":
            existing = named_fields(client.fields(project_id)).get(name.casefold())
            if existing is not None:
                kind = SELECT if data_type == "SINGLE_SELECT" else FIELD
                check_field(existing, kind, data_type, name)
                require(kind != SELECT or set(action["options"]) <= options(existing).keys(),
                        f"Field {name!r} changed since planning. Re-run bootstrap")
                continue
            input_ = {"projectId": project_id, "name": name, "dataType": data_type}
            if action["options"]:
                input_["singleSelectOptions"] = [new_option(value) for value in action["options"]]
            client.mutate("createProjectV2Field", input_, "projectV2Field { __typename }")
            continue

        original = client.field(action["id"])
        check_field(original, SELECT, "SINGLE_SELECT", name)
        existing = options(original)
        missing = [value for value in action["options"] if value not in existing]
        if not missing:
            continue
        # The API replaces the entire array. Omitting an ID can clear item assignments.
        preserved = [{key: value[key] for key in OPTION_KEYS} for value in existing.values()]
        client.mutate("updateProjectV2Field", {
            "fieldId": original["id"],
            "singleSelectOptions": preserved + [new_option(value) for value in missing],
        }, "projectV2Field { __typename }")
        updated = client.field(original["id"])
        check_field(updated, SELECT, "SINGLE_SELECT", name)
        current = options(updated)
        require({value["id"] for value in existing.values()} <= {value["id"] for value in current.values()}
                and set(missing) <= current.keys(), f"Single-select option IDs or requested options changed: {name}")


def milestone_actions(config, milestones, update_due_dates):
    actions = []
    for release in config.releases.values():
        title, target = release["milestone"], release["target_date"]
        live = milestones.get(title)
        due = f"{target}T23:59:59Z" if target else None
        if live is None:
            actions.append({"action": "create", "title": title, "due_on": due})
        elif (live["state"] == "open" and due and (live["due_on"] is None or update_due_dates)
              and (live["due_on"] or "")[:10] != target):
            actions.append({"action": "set_due_date", "title": title, "due_on": due,
                            "number": live["number"]})
    return actions


def apply_milestones(client, repo, milestones, actions, update_due_dates):
    base = f"repos/{repo}/milestones"
    for action in actions:
        title = action["title"]
        # Respect a concurrent milestone close or a due date set after planning.
        current = {row["title"]: row for row in client.milestones(repo)}.get(title)
        if current is None and action["action"] == "create":
            payload = {"title": title}
            if action["due_on"]:
                payload["due_on"] = action["due_on"]
            current = client.rest_write("POST", base, payload)
        elif (current and action["action"] == "set_due_date" and current["state"] == "open"
              and (current["due_on"] is None or update_due_dates)
              and (current["due_on"] or "")[:10] != action["due_on"][:10]):
            current = client.rest_write("PATCH", f"{base}/{current['number']}", {"due_on": action["due_on"]})
        require(current is not None, f"Milestone disappeared during bootstrap: {title}")
        milestones[title] = current


def archive_plan(state, path, config, project_id):
    plan = state.read_json(path)
    require(isinstance(plan, dict) and type(plan.get("schema_version")) is int
            and plan["schema_version"] == 1 and plan.get("team") == config.team
            and plan.get("project_id") == project_id and isinstance(plan.get("archive_item_ids"), list),
            "Invalid archive plan or Project mismatch")
    reviewed = {}
    for row in plan["archive_item_ids"]:
        require(isinstance(row, dict) and isinstance(row.get("project_item_id"), str) and row["project_item_id"]
                and isinstance(row.get("title"), str) and "status" in row and row["status"] is None,
                "Invalid archive plan entry")
        item_id = row["project_item_id"]
        require(item_id not in reviewed, "Duplicate Project item ID in archive plan")
        reviewed[item_id] = row["title"]
    return reviewed


def read_archivable(client, names, project_id, item_id, title):
    item = client.project_item(item_id, names)
    if item is None:
        return False
    return (scope(item, "project").get("id") == project_id and archive_candidate(item)
            and item["content"]["title"] == title)


def seed_fields(client, config, project_id, item_id, fields, epic):
    seeds = {"status": epic["initial_status"], "health": epic["initial_health"], "release_gate": epic["gate"]}
    if not config.project_fields["github_issue_type_name"]:
        seeds["issue_type"] = config.project_fields["issue_type_epic_option"]
    for alias, value in seeds.items():
        field = fields[config.project_fields[alias].casefold()]
        client.update_item(project_id, item_id, field["id"], {"singleSelectOptionId": options(field)[value]["id"]})


def bootstrap(config, state, client, *, apply=False, reviewed_path=None, write_plan=None,
              update_due_dates=False):
    github, names = config.github, config.project_fields
    repo = github["primary_repo"]
    if write_plan is not None:
        parts = state.relative(write_plan)
        if len(parts) == 1:
            parts = ("backups", *parts)
        require(parts[0] == "backups" and parts[-1].endswith(".json"),
                "Write archive plans to a JSON file under backups/")
        write_plan = "/".join(parts)

    with state.bootstrap_lock():
        if reviewed_path and write_plan:
            require(not state.same_file(reviewed_path, write_plan),
                    "--archive-plan and --write-archive-plan must use different files")
        project = client.project(github["org"], github["project_number"])
        project_id = project["id"]
        fields = named_fields(client.fields(project_id))
        status = {"status": actual_name(fields, names["status"])}
        changes = field_actions(config, fields)
        items = client.project_items(project_id, status)
        attached = project_issue_items(items)
        drafts = [{"project_item_id": item["id"], "title": item["content"]["title"], "status": None}
                  for item in items if archive_candidate(item)]
        drafts.sort(key=lambda item: item["project_item_id"])
        milestones = {row["title"]: row for row in client.milestones(repo)}
        milestone_changes = milestone_actions(config, milestones, update_due_dates)
        existing, warnings = verified_epics(config, client.issues(repo))
        label = client.label(repo, github["epic_label"])
        epic_actions = []
        for key, epic in config.epics.items():
            issue = existing.get(key)
            if issue and issue["id"] in attached:
                continue
            if issue and apply and any(item["project"]["id"] == project_id
                                       for item in client.issue_project_items(issue["id"])):
                warnings.append(f"Skipping {key}: already attached since planning")
                continue
            epic_actions.append({
                "action": "attach" if issue else "create_and_attach", "key": key,
                "title": epic["title"], "issue_number": issue["number"] if issue else None,
                "milestone": config.releases[epic["release"]]["milestone"],
                "initial_status": epic["initial_status"], "initial_health": epic["initial_health"],
                "gate": epic["gate"], "owners": epic["owners"],
            })
        create_actions = [action for action in epic_actions if action["action"] == "create_and_attach"]
        option_updates = any(action["action"] == "add_options" for action in changes)
        can_update = not option_updates or client.supports_option_ids()
        if not can_update:
            warnings.append("GitHub cannot preserve existing option IDs. Add the missing options manually before applying.")

        native_id = None
        if names["github_issue_type_name"]:
            native = [row["id"] for row in client.issue_types(project["org_id"])
                      if row["name"] == names["github_issue_type_name"] and row["isEnabled"]]
            require(len(native) == 1, "Configured native issue type must exist and be enabled")
            native_id = native[0]

        label_action = github["epic_label"] if create_actions and label is None else None
        plan = {
            "team": config.team, "mode": "apply" if apply else "dry-run", "project_url": config.project_url,
            "archive_candidates": drafts, "field_actions": changes, "milestone_actions": milestone_changes,
            "epic_actions": epic_actions, "create_label": label_action, "warnings": warnings,
        }
        reviewed = archive_plan(state, reviewed_path, config, project_id) if reviewed_path else {}
        if write_plan:
            state.write_json(write_plan, {"schema_version": 1, "team": config.team,
                                          "project_id": project_id, "archive_item_ids": drafts})
        if not apply:
            return plan

        require(can_update, "Cannot safely update single-select options")
        logins = sorted({owner for action in create_actions for owner in action["owners"]})
        users = client.find_users(logins) if logins else {}
        repository = client.repository(repo) if create_actions else None
        archive_ready = {}
        for item_id, title in reviewed.items():
            if read_archivable(client, status, project_id, item_id, title):
                archive_ready[item_id] = title
            else:
                warnings.append(f"Skipping reviewed archive item {item_id}: draft or status changed")

        apply_fields(client, project_id, changes)
        apply_milestones(client, repo, milestones, milestone_changes, update_due_dates)
        if label_action:
            label = client.rest_write("POST", f"repos/{repo}/labels",
                                      {"name": label_action, "color": "1d76db", "description": "Canonical roadmap epic"})
        if changes or epic_actions:
            fields = named_fields(client.fields(project_id))
            require(not field_actions(config, fields), "Project field readback differs from the applied plan")
            status = {"status": actual_name(fields, names["status"])}
        for action in epic_actions:
            key = action["key"]
            epic = config.epics[key]
            issue = existing.get(key)
            if issue is None:
                details = {
                    "repositoryId": repository["id"], "title": epic["title"],
                    "body": f"<!-- dash-roadmap-epic: {config.team}/{key} -->\n\n{epic['summary']}\n",
                    "milestoneId": milestones[action["milestone"]]["node_id"], "labelIds": [label["node_id"]],
                    "assigneeIds": [users[owner.casefold()] for owner in epic["owners"]],
                }
                if native_id:
                    details["issueTypeId"] = native_id
                issue = client.create_issue(details)
            response = client.mutate("addProjectV2ItemById", {"projectId": project_id, "contentId": issue["id"]},
                                     "item { id }")
            seed_fields(client, config, project_id, scope(response, "item")["id"], fields, epic)

        archived = []
        for item_id, title in archive_ready.items():
            if read_archivable(client, status, project_id, item_id, title):
                result = client.mutate("archiveProjectV2Item", {"projectId": project_id, "itemId": item_id},
                                       "item { id isArchived }")
                archived_item = scope(result, "item")
                require(archived_item.get("id") == item_id and archived_item.get("isArchived") is True,
                        f"GitHub did not confirm archiving Project item {item_id}")
                archived.append(item_id)
            else:
                warnings.append(f"Skipping reviewed archive item {item_id}: draft or status changed")
        return plan | {"archived_item_ids": archived}
