"""Developer queries and opt-in GitHub tracking updates."""

import argparse
import re
from datetime import UTC, datetime, timedelta

from .bootstrap import SELECT, check_field, named_fields, options, verified_epics
from .config import LOGIN, repo_name
from .digest import freshness
from .github_client import API, require, scope
from .pr_hygiene import timestamp
from .sync import TRAILER, field_value

COMMANDS = {
    "show": "Show release gates, epics, and developer queues",
    "link-pr": "Preview or apply PR tracking changes",
    "move": "Preview or apply changes to a Project issue",
}
PRIORITIES = ("critical", "high", "medium", "low")
PRIORITY_LABELS = {f"priority: {level}" for level in PRIORITIES}
SELECT_VALUE = "ProjectV2ItemFieldSingleSelectValue"


def positive_number(value):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        raise argparse.ArgumentTypeError("expected a positive GitHub number")
    return int(value)


def add_arguments(commands):
    command = commands["show"]
    command.add_argument("--refresh", action="store_true", help="Sync a fresh local snapshot from live sources")
    command.add_argument("--release")
    command.add_argument("--epic")
    owner = command.add_mutually_exclusive_group()
    owner.add_argument("--mine", action="store_true", help="Filter by the authenticated GitHub login")
    owner.add_argument("--owner", metavar="LOGIN")
    command.add_argument("--format", choices=("text", "json"), default="text")

    command = commands["link-pr"]
    command.add_argument("--pr", required=True, type=positive_number)
    command.add_argument("--repo", metavar="OWNER/REPO")
    command.add_argument("--epic", required=True)
    command.add_argument("--priority", choices=PRIORITIES)

    command = commands["move"]
    target = command.add_mutually_exclusive_group(required=True)
    target.add_argument("--epic")
    target.add_argument("--issue", type=positive_number)
    command.add_argument("--repo", metavar="OWNER/REPO", help="Repository for --issue (defaults to the primary repo)")
    command.add_argument("--status")
    command.add_argument("--health")
    for name in ("link-pr", "move"):
        commands[name].add_argument("--assign", metavar="LOGIN|@me")
        commands[name].add_argument("--apply", action="store_true", help="Apply the requested GitHub mutations")


def load_snapshot(state, team, config):
    snapshot = state.read_json("roadmap-state.json")
    if (not isinstance(snapshot, dict) or type(snapshot.get("schema_version")) is not int
            or snapshot["schema_version"] != 1 or snapshot.get("team") != team):
        raise ValueError("Expected a version 1 snapshot for the selected team")
    if snapshot.get("project_url") != config.project_url:
        raise ValueError("Snapshot Project does not match the configured team")
    return snapshot


def read_object(client, endpoint):
    result, _ = client.request("GET", f"{API}/{endpoint}")
    require(isinstance(result, dict), f"Missing GitHub object: {endpoint}")
    return result


def resolve_login(client, login):
    if login is None:
        return None
    if login == "@me":
        login = read_object(client, "user").get("login")
        require(isinstance(login, str) and LOGIN.fullmatch(login), "Cannot resolve the authenticated GitHub login")
    if not LOGIN.fullmatch(login):
        raise ValueError(f"Invalid GitHub login: {login!r}")
    return login


def reviewers(pr):
    return sorted({login for ask in pr.get("asks", []) for login in ask["approvers"]}
                  | set(pr.get("objectors", [])), key=str.casefold)


def validate_show_filters(config, args):
    if args.release is not None and args.release not in config.releases:
        raise ValueError(f"Unknown release {args.release!r}. See teams/{config.team}/releases.yml for release IDs.")
    if args.epic is not None:
        epic_definition(config, args.epic)


def show(config, state, client, args, *, now=None):
    try:
        snapshot = load_snapshot(state, config.team, config)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"No roadmap snapshot. Run show --team {config.team} --refresh "
                                "with the same state directory.") from exc

    generated, _ = timestamp(snapshot.get("generated_at"))
    max_age = config.pr_hygiene["max_snapshot_age_hours"]
    stale = (now if now is not None else datetime.now(UTC)) - generated > timedelta(hours=max_age)
    warnings = [f"Roadmap snapshot is stale (older than {max_age} hours). Run show with --refresh."] if stale else []
    owner = resolve_login(client, "@me") if args.mine else args.owner
    if owner is not None and not LOGIN.fullmatch(owner):
        raise ValueError(f"Invalid GitHub login: {owner!r}")
    login = owner.casefold() if owner else None
    epics = []
    for epic in snapshot["epics"]:
        if (args.release and epic["release"] != args.release) or (args.epic and epic["key"] != args.epic):
            continue
        prs = epic["linked_prs"]
        if login:
            prs = [pr for pr in prs if login == (pr["author"] or "").casefold()
                   or login in {name.casefold() for name in reviewers(pr)}]
            if not prs and login not in {name.casefold() for name in epic["owners"]}:
                continue
        epics.append({**epic, "linked_prs": prs})

    epic_keys = {epic["key"] for epic in epics}
    selected = next((epic for epic in snapshot["epics"] if epic["key"] == args.epic), {})
    gate_name = selected.get("gate") or config.epics.get(args.epic, {}).get("gate")
    owners = snapshot["owners"]
    if login:
        owners = [row for row in owners if row["login"].casefold() == login]
    elif args.release or args.epic:
        owners = [row for row in owners if epic_keys.intersection(row["owned_epics"])]
    view = {
        **{key: snapshot[key] for key in ("schema_version", "team", "active_release", "generated_at", "project_url",
                                          "pr_hygiene", "github_read_errors")},
        "filters": {"release": args.release, "epic": args.epic, "owner": owner},
        "stale": stale,
        "warnings": warnings,
        "progress_available": not {"project", "epic_links"}.intersection(snapshot["github_read_errors"]),
        "releases": [row for row in snapshot["releases"] if (not args.release or row["id"] == args.release)
                     and (not args.epic or row["id"] == selected.get("release"))],
        "gates": [gate for gate in snapshot["gates"] if (not args.release or gate["release"] == args.release)
                  and (not args.epic or gate["name"] == gate_name)],
        "epics": epics,
        "owners": owners,
        "unmapped_prs": [pr for pr in snapshot["unmapped_prs"]
                         if not login or (pr["author"] or "").casefold() == login],
    }
    return view if args.format == "json" else render_show(view, freshness(snapshot))


def display(value):
    if value is None:
        return "unknown"
    return " ".join("".join(char for char in str(value) if char.isprintable() or char.isspace()).split())


def render_pr(pr):
    people = ", ".join(reviewers(pr))
    stage = pr.get("stage") or pr.get("hygiene_status")
    review = f" | Review: {display(people)}" if people else ""
    late = f" | {display(pr['lateness'])}" if pr.get("lateness") else ""
    author = f"@{display(pr['author'])}" if pr["author"] else "Unknown author"
    return f"{display(pr['key'])} {display(pr['title'])} | {author} | {display(stage)}{late}{review}"


def render_show(view, warning):
    lines = [f"{view['team']} roadmap | Active release {display(view['active_release'])}",
             f"Snapshot {display(view['generated_at'])} | {display(view['project_url'])}", display(warning)]
    lines.extend(f"Warning: {message}" for message in view["warnings"])
    if error := view["pr_hygiene"].get("error"):
        lines.append(f"  PR Hygiene: {display(error)}")
    lines.extend(f"  {display(source)}: {display(error)}" for source, error in view["github_read_errors"].items())
    lines.extend(["", "Release gates"])
    for gate in view["gates"]:
        blocking = " | blocking" if gate["blocking"] else ""
        target = gate["target_date"] or "unscheduled"
        progress = (f"{gate['epics_done']}/{gate['epics_total']} done ({gate['completion_pct']}%)"
                    if view["progress_available"] else "Progress unavailable")
        lines.append(f"  {display(gate['release'])} / {display(gate['name'])}: {progress} | Target {display(target)}{blocking}")
    if not view["gates"]:
        lines.append("  No matching gates.")

    lines.extend(["", "Epics"])
    for epic in view["epics"]:
        health = f" | PR Hygiene health: {display(epic['derived_health'])}" if epic.get("derived_health") else ""
        issue = f" | {display(epic['issue_url'])}" if epic.get("issue_url") else ""
        lines.append(f"  {display(epic['key'])} {display(epic['title'])}{issue}")
        lines.append(f"    {display(epic['status'])} | Health: {display(epic['health'])}{health}")
        lines.append(f"    Owners: {display(', '.join(epic['owners']))} | {display(epic['pr_hygiene_summary'])}")
        lines.extend(f"    Blocker: {display(reason)}" for reason in epic["blocked_reasons"])
        for pr in epic["linked_prs"]:
            lines.append(f"      {render_pr(pr)}")
            if pr.get("next_action"):
                lines.append(f"        Next: {display(pr['next_action'])}")
    if not view["epics"]:
        lines.append("  No matching epics.")

    lines.extend(["", "Owner queues and slots"])
    for row in view["owners"]:
        capped = " (capped)" if row["slot_capped"] else ""
        lines.append(f"  @{display(row['login'])}: {display(row['owed_reviews_count'])} reviews owed | "
                     f"{display(row['active_prs'])}/{display(row['slot_limit'])} PR slots{capped}")
    if not view["owners"]:
        lines.append("  No matching owner queue data.")

    lines.extend(["", "Unmapped PRs (team scope)"])
    lines.extend(f"  {render_pr(pr)}" for pr in view["unmapped_prs"])
    if not view["unmapped_prs"]:
        lines.append("  No matching unmapped PRs.")
    return "\n".join(lines)


def epic_definition(config, key):
    if key not in config.epics:
        raise ValueError(f"Unknown epic {key!r}. See teams/{config.team}/releases.yml for epic keys.")
    return config.epics[key]


def tracked_repo(config, value):
    repo = repo_name(config.github["primary_repo"] if value is None else value)
    if repo not in config.repos:
        raise ValueError(f"Repository {repo!r} is outside the roadmap team")
    return repo


def live_epic(config, client, key):
    issues, _ = verified_epics(config, client.issues(config.github["primary_repo"]))
    return issues.get(key)


def epic_issue_number(config, state, client, key):
    try:
        snapshot = load_snapshot(state, config.team, config)
    except FileNotFoundError:
        pass
    else:
        for epic in snapshot["epics"]:
            number = epic.get("issue_number")
            if epic["key"] == key and type(number) is int and number > 0:
                return number
    issue = live_epic(config, client, key)
    return issue["number"] if issue else None


def pr_trailers(body, key, repo, primary, issue_number):
    existing = {match.lower() for match in TRAILER.findall(body)}
    lines = [] if key.lower() in existing else [f"Roadmap: {key}"]
    if issue_number is not None:
        qualified = re.escape(f"{primary}#{issue_number}")
        url = re.escape(f"https://github.com/{primary}/issues/{issue_number}")
        local = rf"|(?<![\w./#-])#{issue_number}" if repo == primary else ""
        if not re.search(rf"(?:(?<![\w./-]){qualified}|{url}{local})(?![\w/])", body, re.IGNORECASE):
            reference = f"#{issue_number}" if repo == primary else f"{primary}#{issue_number}"
            lines.append(f"Part of {reference}")
    return lines, existing


def resolve_assignee(client, repo, login):
    login = resolve_login(client, login)
    if login is not None and not client.can_assign(repo, login):
        raise ValueError(f"GitHub login {login!r} cannot be assigned in {repo}")
    return login


def is_assigned(subject, login):
    rows = subject.get("assignees")
    require(isinstance(rows, list) and all(isinstance(row, dict) and isinstance(row.get("login"), str)
                                          for row in rows),
            "Incomplete GitHub assignee data")
    return login.casefold() in {row["login"].casefold() for row in rows}


def add_assignee(client, issue_endpoint, login):
    result = client.rest_write("POST", f"{issue_endpoint}/assignees", {"assignees": [login]})
    require(is_assigned(result, login), f"GitHub did not assign {login} on {issue_endpoint}")


def plan_result(config, args, changes, **target):
    return {"team": config.team, "mode": "apply" if args.apply else "dry-run", **target, "changes": changes}


def link_pr(config, state, client, args):
    epic = epic_definition(config, args.epic)
    primary = config.github["primary_repo"]
    repo = tracked_repo(config, args.repo)
    login = resolve_assignee(client, repo, args.assign)
    number = epic_issue_number(config, state, client, args.epic)
    milestone = None
    if repo == primary:
        title = config.releases[epic["release"]]["milestone"]
        milestone = next((row for row in client.milestones(repo) if row["title"] == title), None)
        require(milestone is not None and type(milestone.get("number")) is int and milestone["number"] > 0,
                f"Release milestone {title!r} was not found in {repo}")
    label = None
    if args.priority:
        name = f"priority: {args.priority}"
        label = client.label(repo, name)
        require(label is not None and label.get("name") == name and label.get("node_id"),
                f"Priority label {name!r} was not found in {repo}")

    pull_endpoint = f"repos/{repo}/pulls/{args.pr}"
    issue_endpoint = f"repos/{repo}/issues/{args.pr}"
    labels_endpoint = f"{issue_endpoint}/labels?per_page=100"
    pull = read_object(client, pull_endpoint)
    require(pull.get("number") == args.pr and isinstance(pull.get("title"), str) and "body" in pull
            and (pull["body"] is None or isinstance(pull["body"], str)), "Incomplete or unexpected PR read")
    body = pull["body"] or ""
    trailers, existing_trailers = pr_trailers(body, args.epic, repo, primary, number)
    other_epics = sorted(existing_trailers - {args.epic.lower()})
    warnings = [f"PR already has Roadmap trailers for other epic keys: {', '.join(other_epics)}"] if other_epics else []
    changes = []
    if trailers:
        changes.append({"action": "append_pr_body", "lines": trailers})
    previous = pull["milestone"] if milestone else None
    set_milestone = milestone and (previous or {}).get("number") != milestone["number"]
    if set_milestone:
        previous_milestone = {"title": previous["title"], "number": previous["number"]} if previous else None
        changes.append({"action": "set_milestone", "title": milestone["title"], "number": milestone["number"],
                        "previous_milestone": previous_milestone})
    add_label, remove_labels = False, []
    if label:
        labels = {row["name"]: row for row in client.rest_list(labels_endpoint)}
        add_label = label["name"] not in labels
        remove_labels = [labels[name] for name in sorted(labels) if name.casefold() in PRIORITY_LABELS
                         and name != label["name"]]
        if add_label:
            changes.append({"action": "add_label", "name": label["name"]})
        if remove_labels:
            changes.append({"action": "remove_labels", "names": [row["name"] for row in remove_labels]})
        if add_label or remove_labels:
            require(pull.get("node_id") and all(row.get("node_id") for row in remove_labels),
                    "Missing GitHub node IDs for priority label update")
    assign = login is not None and not is_assigned(pull, login)
    if assign:
        changes.append({"action": "add_assignee", "login": login})

    if args.apply:
        if trailers:
            existing = body.rstrip("\r\n")
            updated = (existing + "\n\n" if existing else "") + "\n".join(trailers)
            result = client.rest_write("PATCH", pull_endpoint, {"body": updated})
            require(result.get("body") == updated, "GitHub did not save the PR body")
        if set_milestone:
            result = client.rest_write("PATCH", issue_endpoint, {"milestone": milestone["number"]})
            require((result.get("milestone") or {}).get("number") == milestone["number"],
                    "GitHub did not set the PR milestone")
        if add_label or remove_labels:
            if add_label:
                client.mutate("addLabelsToLabelable", {"labelableId": pull["node_id"], "labelIds": [label["node_id"]]},
                              "clientMutationId")
            if remove_labels:
                client.mutate("removeLabelsFromLabelable", {"labelableId": pull["node_id"],
                              "labelIds": [row["node_id"] for row in remove_labels]}, "clientMutationId")
            names = {row["name"] for row in client.rest_list(labels_endpoint) if row["name"].casefold() in PRIORITY_LABELS}
            require(names == {label["name"]}, "GitHub did not save the requested priority")
        if assign:
            add_assignee(client, issue_endpoint, login)
    return plan_result(config, args, changes, repo=repo, pr=args.pr, title=pull["title"], epic=args.epic,
                       epic_issue=number, existing_roadmap_trailers=sorted(existing_trailers), warnings=warnings)


def project_option(fields, name, requested):
    field = fields.get(name.casefold())
    check_field(field, SELECT, "SINGLE_SELECT", name)
    available = options(field)
    matches = [option for label, option in available.items() if label.casefold() == requested.casefold()]
    if len(matches) != 1:
        reason = "Ambiguous" if matches else "Invalid"
        choices = ", ".join(available) or "none"
        raise ValueError(f"{reason} {field['name']} {requested!r}. Valid options: {choices}")
    return field, matches[0]


def checked_item(client, item_id, project_id, issue_id, names):
    item = client.project_item(item_id, names)
    require(item is not None and item.get("id") == item_id and item.get("isArchived") is False
            and scope(item, "project").get("id") == project_id and item.get("type") == "ISSUE"
            and scope(item, "content").get("id") == issue_id,
            "Expected an active Project item for the selected issue")
    return item


def move(config, client, args):
    requested = {alias: value for alias in ("status", "health") if (value := getattr(args, alias)) is not None}
    if not requested and args.assign is None:
        raise ValueError("move requires at least one of --status, --health, or --assign")
    if args.repo is not None and args.epic is not None:
        raise ValueError("--repo requires --issue")
    repo = tracked_repo(config, args.repo)
    epic = None
    if args.epic is not None:
        epic_definition(config, args.epic)
        epic = live_epic(config, client, args.epic)
        require(epic is not None, f"No trusted issue marker found for epic {args.epic!r}")
    number = epic["number"] if epic else args.issue
    repository_url = f"{API}/repos/{repo}"
    endpoint = f"repos/{repo}/issues/{number}"
    issue = read_object(client, endpoint)
    issue_id = issue.get("node_id")
    issue_repo = issue.get("repository_url")
    require(issue.get("number") == number and isinstance(issue.get("title"), str) and issue_id
            and isinstance(issue_repo, str) and issue_repo.casefold() == repository_url.casefold()
            and "pull_request" not in issue and (epic is None or issue_id == epic["id"]),
            f"Expected issue {repo}#{number}")
    project_id = client.project(config.github["org"], config.github["project_number"])["id"]
    items = [row["id"] for row in client.issue_project_items(issue_id) if scope(row, "project")["id"] == project_id]
    require(len(items) == 1, f"Expected one item on {config.project_url} for issue {repo}#{number}")
    item_id = items[0]

    fields = named_fields(client.fields(project_id)) if requested else {}
    selections = {alias: project_option(fields, config.project_fields[alias], value)
                  for alias, value in requested.items()}
    names = {alias: field["name"] for alias, (field, _) in selections.items()}
    item = checked_item(client, item_id, project_id, issue_id, names)
    changes = []
    for alias, (field, option) in selections.items():
        if field_value(item, alias, SELECT_VALUE, "optionId") != option["id"]:
            changes.append({"action": "set_project_field", "field": field["name"], "field_id": field["id"],
                            "option": option["name"], "option_id": option["id"]})
    login = resolve_assignee(client, repo, args.assign)
    assign = login is not None and not is_assigned(issue, login)

    if args.apply and changes:
        for change in changes:
            client.update_item(project_id, item_id, change["field_id"], {"singleSelectOptionId": change["option_id"]})
        readback = checked_item(client, item_id, project_id, issue_id, names)
        for alias, (_, option) in selections.items():
            require(field_value(readback, alias, SELECT_VALUE, "optionId") == option["id"],
                    f"GitHub did not set {names[alias]} to {option['name']!r}")
    if assign:
        changes.append({"action": "add_assignee", "login": login})
        if args.apply:
            add_assignee(client, endpoint, login)
    return plan_result(config, args, changes, repo=repo, issue=number, title=issue["title"], epic=args.epic,
                       project_id=project_id, project_item_id=item_id)
