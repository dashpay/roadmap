
"""Build the deterministic roadmap snapshot and plan bot-owned summary updates."""

import re
from collections import Counter, defaultdict
from datetime import UTC, date, datetime

from .bootstrap import (
    FIELD,
    SELECT,
    actual_name,
    check_field,
    named_fields,
    project_issue_items,
    verified_epics,
)
from .config import REPO_PATTERN
from .github_client import IncompleteReadError, key_from_node, require
from .pr_hygiene import isoformat, read_snapshot

TRAILER = re.compile(r"^[ \t]*Roadmap:[ \t]*([a-z0-9._/-]+)[ \t]*\r?$",
                     re.IGNORECASE | re.MULTILINE | re.ASCII)
REFERENCE = re.compile(
    rf"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?|part[ \t]+of|refs?)[ \t]+"
    rf"(?:(?P<repo>{REPO_PATTERN}))?#(?P<number>[1-9][0-9]{{0,18}})(?![A-Za-z0-9_/])",
    re.IGNORECASE | re.ASCII,
)
LATE = {"late", "very-late"}
UNMAPPED_THRESHOLD = 5


def pr_key(identity):
    return f"{identity[0]}#{identity[1]}"


def pull_url(identity):
    return f"https://github.com/{identity[0]}/pull/{identity[1]}"


def issue_url(identity):
    return f"https://github.com/{identity[0]}/issues/{identity[1]}"


def issue_links(client, epics):
    links = defaultdict(set)
    cache = {}
    for key, issue in epics.items():
        pending = [issue]
        visited = set()
        while pending:
            related = pending.pop()
            node_id = related["id"]
            if node_id in visited:
                continue
            visited.add(node_id)
            links[key_from_node(related)].add(key)
            if node_id not in cache:
                cache[node_id] = client.subissues(node_id)
            pending.extend(cache[node_id])
    return links


def epic_keys(config, pr, identity, issue_epics):
    body = pr["body"]
    trailers = {match.lower() for match in TRAILER.findall(body)} & config.epics.keys()
    if trailers:
        return sorted(trailers)
    references = {key_from_node(issue) for issue in pr["closing_issues"]}
    references.update(((match["repo"] or identity[0]).lower(), int(match["number"]))
                      for match in REFERENCE.finditer(body))
    linked = set().union(*(issue_epics.get(reference, set()) for reference in references))
    if linked:
        return sorted(linked)
    override = config.pr_overrides.get(identity)
    return [override] if override is not None else []


def is_in_scope(config, repo, pr):
    settings = config.repos[repo]
    milestone = (pr["milestone"] or {}).get("title", "")
    return (pr["baseRefName"] in settings["tracked_branches"]
            or milestone == config.releases[config.active_release]["milestone"]
            or any(milestone.startswith(prefix) for prefix in settings["milestone_prefixes"]))


def pull_state(pr, identity, hygiene):
    row, error = hygiene.lookup(identity)
    data = row or {}
    late, asks = data.get("lateness"), data.get("asks", [])
    blockers, objectors = data.get("blockers", []), data.get("objectors", [])
    attention = late in LATE or blockers or asks or objectors
    result = {
        "key": pr_key(identity), "repo": identity[0], "number": identity[1], "title": pr["title"],
        "url": pull_url(identity), "author": (pr["author"] or {}).get("login"), "draft": pr["isDraft"],
        "hygiene_status": "unknown" if error else "needs_attention" if attention else "clean",
        "stage": data.get("stage"), "engine_state": data.get("engine_state"), "lateness": late,
        "asks": asks, "objectors": objectors, "blockers": blockers, "next_action": data.get("next_action"),
        "since": data.get("since"),
    }
    if error:
        result["hygiene_error"] = error
    return result


def validate_pr(pr, repo):
    identity = key_from_node(pr)
    require(identity[0] == repo and all(isinstance(pr.get(key), str) for key in ("title", "body", "baseRefName"))
            and type(pr.get("isDraft")) is bool and isinstance(pr.get("closing_issues"), list)
            and all(key in pr for key in ("milestone", "author", "mergeable", "reviewDecision")),
            f"Incomplete PR read for {pr_key(identity)}")
    milestone, author = pr["milestone"], pr["author"]
    require(milestone is None or (isinstance(milestone, dict) and isinstance(milestone.get("title"), str)),
            f"Incomplete PR milestone for {pr_key(identity)}")
    require(author is None or (isinstance(author, dict) and isinstance(author.get("login"), str)),
            f"Incomplete PR author for {pr_key(identity)}")
    for issue in pr["closing_issues"]:
        key_from_node(issue)
    return identity


def field_value(item, alias, kind, value):
    require(alias in item, f"Project item is missing field lookup: {alias}")
    entry = item[alias]
    if entry is None:
        return None
    require(isinstance(entry, dict) and entry.get("__typename") == kind
            and isinstance(entry.get(value), str), f"Invalid Project item field value: {alias}")
    return entry[value]


def epic_state(epic, issue, item, prs, complete):
    def value(alias):
        return field_value(item, alias, "ProjectV2ItemFieldSingleSelectValue", "name") if item is not None else None

    health = value("health")
    reasons = set()
    for pr in prs:
        if pr["hygiene_status"] == "unknown":
            reasons.add(pr["hygiene_error"])
        elif not pr["draft"]:
            reasons.update(pr["blockers"])
    if not complete and not reasons:
        reasons.add("Incomplete GitHub or PR Hygiene data")
    late = sum(pr["lateness"] in LATE for pr in prs)
    if not complete:
        derived, summary = "Unknown", "Unknown (incomplete PR Hygiene or GitHub data)"
    else:
        derived = ("Blocked" if health == "Blocked" or any(pr["objectors"] for pr in prs)
                   else "At Risk" if late or health == "At Risk" else "On Track")
        stages = Counter(pr["stage"] for pr in prs)
        detail = ", ".join(f"{count} {stage}" for stage, count in sorted(stages.items()))
        noun = "PR" if len(prs) == 1 else "PRs"
        summary = f"{len(prs)} open {noun}, {late} late" + (f" ({detail})" if detail else "")
    return {
        "key": epic["key"], "issue_number": issue["number"] if issue else None,
        "issue_url": issue_url(key_from_node(issue)) if issue else None,
        "project_item_id": item["id"] if item else None,
        "title": issue["title"] if issue else epic["title"], "release": epic["release"],
        "gate": value("gate") if item is not None else epic["gate"], "status": value("status"),
        "health": health, "derived_health": derived, "hygiene_complete": complete,
        "owners": epic["owners"], "linked_prs": prs, "pr_hygiene_summary": summary[:160],
        "blocked_reasons": sorted(reasons),
    }


def gate_states(config, epics, now, sources_complete):
    statuses = {name: category for category, names in config.status_mapping.items() for name in names}
    result = []
    for gate in config.gates.values():
        roster = [epic for epic in epics if epic["gate"] == gate["name"]]
        counts = Counter(statuses.get(epic["status"]) for epic in roster)
        total = len(roster) - counts["ignored"]
        prs = {pr["key"]: pr for epic in roster if statuses.get(epic["status"]) != "ignored"
               for pr in epic["linked_prs"]}
        stages = Counter(pr["stage"] or "unknown" for pr in prs.values())
        target = gate["target_date"]
        result.append({
            **gate, "days_to_gate": (date.fromisoformat(target) - now.date()).days if target else None,
            "epics_total": total, "epics_done": counts["done"], "epics_in_review": counts["in_review"],
            "epics_in_progress": counts["in_progress"], "epics_todo": counts["todo"],
            "completion_pct": round(100 * counts["done"] / total, 1) if total else 0,
            "open_prs_by_stage": dict(sorted(stages.items())),
            "late_prs_count": sum(pr["lateness"] in LATE for pr in prs.values()),
            "hygiene_complete": sources_complete and all(epic["hygiene_complete"] for epic in roster),
        })
    return result


def owner_states(config, epics, unmapped, hygiene, prs, prs_complete):
    owners, display = defaultdict(list), {}
    for epic in epics:
        for login in epic["owners"]:
            owners[login.casefold()].append(epic)
            display.setdefault(login.casefold(), login)
    complete = all(hygiene.repo_available(repo) for repo in config.repos)
    limits = {repo: hygiene.repo_data.get(repo, {}).get("slot_limit") for repo in config.repos}
    known_limits = {limit for limit in limits.values() if type(limit) is int and limit > 0}
    result = []
    for login, roster in sorted(owners.items()):
        person = hygiene.people.get(login, {})
        wip = {repo.lower(): count for repo, count in person.get("wip", {}).items()
               if repo.lower() in config.repos}
        owes = {owed["pr"].lower() for owed in person.get("owes", [])
                if owed["pr"].split("#")[0].lower() in config.repos}
        authored = [pr for pr in prs if (pr["author"] or "").casefold() == login]
        lateness_complete = hygiene.available and prs_complete and all(
            pr["hygiene_status"] != "unknown" for pr in authored
        )
        result.append({
            "login": display[login], "owned_epics": sorted(epic["key"] for epic in roster),
            "owed_reviews_count": len(owes) if complete else None,
            "active_prs": sum(wip.values()) if complete else None,
            "slot_limit": next(iter(known_limits)) if complete and len(known_limits) == 1 else None,
            "slot_capped": any(type(limits[repo]) is int and limits[repo] > 0 and count >= limits[repo]
                               for repo, count in wip.items()) if complete else None,
            "late_prs_count": sum(pr["lateness"] in LATE for pr in authored) if lateness_complete else None,
            "unmapped_prs_authored": [pr["key"] for pr in unmapped if (pr["author"] or "").casefold() == login],
            "hygiene_available": complete,
        })
    return result


def recommendations(config, epics, owners, unmapped, github_prs, github_complete):
    actions = []

    def add(kind, priority, summary, *, epic_key=None, pr_keys=(), actors=()):
        ordered_actors = sorted(set(actors), key=lambda actor: (actor.casefold(), actor))
        actions.append({"kind": kind, "priority": priority, "summary": summary, "epic_key": epic_key,
                        "pr_keys": list(pr_keys), "actors": ordered_actors})

    for epic in epics:
        gate = config.gates.get(epic["gate"], {})
        if (not epic["hygiene_complete"] or epic["gate"] not in config.active_gates or not gate.get("blocking")
                or epic["status"] in config.status_mapping["ignored"]):
            continue
        for pr in epic["linked_prs"]:
            live = github_prs[(pr["repo"], pr["number"])]
            if pr["draft"]:
                continue
            if (pr["stage"] == "mergeable" and live["mergeable"] == "MERGEABLE"
                    and live["reviewDecision"] not in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}):
                add("merge_ready", "high", f"Land {pr['key']} for {epic['title']}", epic_key=epic["key"],
                    pr_keys=[pr["key"]], actors=[pr["author"]] if pr["author"] else epic["owners"])
            if pr["lateness"] in LATE:
                actors = [*pr["objectors"], *(login for ask in pr["asks"] for login in ask["approvers"])]
                if not actors and pr["author"]:
                    actors = [pr["author"]]
                next_action = pr["next_action"] or "Follow up"
                add("late_blocking_pr", "high", f"{pr['key']} is {pr['lateness']}. {next_action}",
                    epic_key=epic["key"], pr_keys=[pr["key"]], actors=actors)
        if epic["health"] == "At Risk" and epic["status"] in config.status_mapping["todo"]:
            add("open_decision", "medium", f"Resolve {epic['title']}", epic_key=epic["key"], actors=epic["owners"])
    for owner in owners:
        if owner["slot_capped"]:
            add("slot_capped", "medium", f"{owner['login']} has reached a review slot limit", actors=[owner["login"]])
    if github_complete and len(unmapped) >= UNMAPPED_THRESHOLD:
        add("unmapped_prs", "low", f"Map {len(unmapped)} in-scope PRs to roadmap epics",
            pr_keys=[pr["key"] for pr in unmapped])
    ranks = {"high": 0, "medium": 1, "low": 2}
    return sorted(actions, key=lambda row: (ranks[row["priority"]], row["kind"], row["epic_key"] or "",
                                           row["pr_keys"], row["actors"]))


def sync(config, state, client, *, sync_project=False, apply=False, hygiene_reader=read_snapshot, now=None):
    state.validate()
    warnings, github_errors = [], {}
    github, fields = config.github, config.project_fields
    project_id, summary_field, attachments, verified, links = None, None, {}, {}, {}
    names = {alias: fields[alias] for alias in ("status", "release_gate", "health", "pr_hygiene_summary")}
    names["gate"] = names.pop("release_gate")
    names["summary"] = names.pop("pr_hygiene_summary")

    try:
        project_id = client.project(github["org"], github["project_number"])["id"]
        project_fields = named_fields(client.fields(project_id))
        for alias, name in names.items():
            field = project_fields.get(name.casefold())
            if field is not None:
                kind, data_type = ((FIELD, "TEXT") if alias == "summary"
                                   else (SELECT, "SINGLE_SELECT"))
                check_field(field, kind, data_type, name)
        names = {alias: actual_name(project_fields, name) for alias, name in names.items()}
        summary_field = project_fields.get(fields["pr_hygiene_summary"].casefold())
        attachments = project_issue_items(client.project_items(project_id, names))
        for item in attachments.values():
            for alias in names:
                kind, attr = (("ProjectV2ItemFieldTextValue", "text") if alias == "summary"
                              else ("ProjectV2ItemFieldSingleSelectValue", "name"))
                field_value(item, alias, kind, attr)
    except IncompleteReadError as exc:
        github_errors["project"] = str(exc)
        attachments = {}
        summary_field = None

    try:
        verified, warnings = verified_epics(config, client.issues(github["primary_repo"]))
        links = issue_links(client, verified)
    except IncompleteReadError as exc:
        github_errors["epic_links"] = str(exc)

    live_prs = {}
    for repo in config.repos:
        try:
            collected = {}
            for pr in client.open_prs(repo):
                identity = validate_pr(pr, repo)
                require(identity not in collected, f"Duplicate GitHub PR: {pr_key(identity)}")
                collected[identity] = pr
            live_prs.update(collected)
        except IncompleteReadError as exc:
            github_errors[repo] = str(exc)

    hygiene = hygiene_reader(config.pr_hygiene, config.repos, now=now)
    now = now or datetime.now(UTC)
    linked, unmapped, all_prs = defaultdict(list), [], []
    for identity, live in sorted(live_prs.items()):
        pr = pull_state(live, identity, hygiene)
        all_prs.append(pr)
        keys = epic_keys(config, live, identity, links)
        if keys:
            for key in keys:
                linked[key].append(pr)
        elif is_in_scope(config, identity[0], live):
            unmapped.append(pr)

    github_complete = not github_errors
    scopes_complete = github_complete and hygiene.available
    epics, summary_updates = [], []
    for key, epic in config.epics.items():
        issue = verified.get(key)
        item = attachments.get(issue["id"]) if issue else None
        prs = linked[key]
        complete = scopes_complete and all(pr["hygiene_status"] != "unknown" for pr in prs)
        record = epic_state(epic, issue, item, prs, complete)
        epics.append(record)
        if (sync_project and complete and summary_field and item and not item["isArchived"]
                and field_value(item, "summary", "ProjectV2ItemFieldTextValue", "text") != record["pr_hygiene_summary"]):
            summary_updates.append({"epic_key": key, "item_id": item["id"],
                                    "value": record["pr_hygiene_summary"]})

    prs_complete = not github_errors.keys() & config.repos.keys()
    owners = owner_states(config, epics, unmapped, hygiene, all_prs, prs_complete)
    unknown = sum(pr["hygiene_status"] == "unknown" for pr in all_prs)
    totals = {"open_prs": len(all_prs), "linked_prs": len({pr["key"] for prs in linked.values() for pr in prs}),
              "unmapped_prs": len(unmapped), "unknown_prs": unknown}
    missing = sum(pr.get("hygiene_error") == "missing_from_pr_hygiene" for pr in all_prs)
    snapshot = {
        "schema_version": 1, "team": config.team, "active_release": config.active_release,
        "active_gates": config.active_gates, "generated_at": isoformat(now), "project_url": config.project_url,
        "pr_hygiene": hygiene.metadata() | {"dashboard_url": config.pr_hygiene["dashboard_url"],
                                           "missing_prs_count": missing},
        "releases": list(config.releases.values()), "gates": gate_states(config, epics, now, scopes_complete),
        "epics": epics, "owners": owners, "unmapped_prs": unmapped,
        "recommended_actions": recommendations(config, epics, owners, unmapped, live_prs, github_complete),
        "github_read_errors": github_errors, "totals": totals,
    }
    state.write_json("roadmap-state.json", snapshot)

    applied = []
    if apply and sync_project and summary_updates:
        live_field = named_fields(client.fields(project_id)).get(fields["pr_hygiene_summary"].casefold())
        check_field(live_field, FIELD, "TEXT", fields["pr_hygiene_summary"])
        require(live_field["id"] == summary_field["id"], "PR Hygiene Summary field changed since planning")
        for update in summary_updates:
            item = client.project_item(update["item_id"], {"summary": live_field["name"]})
            if not item or item["isArchived"] or item["project"]["id"] != project_id:
                continue
            if field_value(item, "summary", "ProjectV2ItemFieldTextValue", "text") == update["value"]:
                continue
            client.update_item(project_id, item["id"], live_field["id"], {"text": update["value"]})
            readback = client.project_item(item["id"], {"summary": live_field["name"]})
            require(readback and field_value(readback, "summary", "ProjectV2ItemFieldTextValue", "text")
                    == update["value"], "PR Hygiene Summary write did not persist")
            applied.append(update["epic_key"])

    if sync_project and summary_field is None:
        warnings.append("PR Hygiene Summary field is unavailable. Run bootstrap to review missing fields")
    return {
        "team": config.team, "github_read_errors": github_errors, "pr_hygiene": snapshot["pr_hygiene"],
        **totals, "epics": len(epics),
        "summary_updates": summary_updates, "applied_summaries": applied, "warnings": warnings,
    }
