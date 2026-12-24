"""Read-only developer views of the release graph."""

import os
import re
from dataclasses import asdict
from pathlib import Path

from . import actions
from .config import LOGIN
from .drift import clock
from .github_client import require
from .graph import available, effective, unread_gate, valid_time
from .register import ENDPOINTS
from .state_guard import UnsafeStatePathError
from .sync import SCHEMA_VERSION, SNAPSHOT

DEFAULT_DEV_STATE_DIR = "~/.dash-roadmap-dev"
REGISTER_NOTICE = "Decisions Register is not connected. Set DASH_ROADMAP_DECISIONS_TOKEN."


def add_arguments(command):
    command.add_argument("--refresh", action="store_true", help="Sync a fresh developer snapshot")
    command.add_argument("--release")
    command.add_argument("--epic", metavar="R-n")
    owner = command.add_mutually_exclusive_group()
    owner.add_argument("--mine", action="store_true", help="Filter by the authenticated GitHub login")
    owner.add_argument("--owner", metavar="LOGIN")
    command.add_argument("--format", choices=("text", "json"), default="text")


def developer_state_dir(explicit, bot_root):
    path = explicit or os.environ.get("DASH_ROADMAP_DEV_STATE_DIR") or DEFAULT_DEV_STATE_DIR
    root = Path(path).expanduser().resolve()
    bot = Path(bot_root).expanduser().resolve()
    if Path(str(root).casefold()).is_relative_to(Path(str(bot).casefold())):
        raise UnsafeStatePathError("Developer views require a separate state root")
    return path


def load_snapshot(state, team):
    snapshot = state.read_json(SNAPSHOT)
    if (not isinstance(snapshot, dict) or type(snapshot.get("schema_version")) is not int
            or snapshot["schema_version"] != SCHEMA_VERSION or snapshot.get("team") != team):
        raise ValueError("Expected a version 2 snapshot for the selected team. Run sync or show --refresh.")
    graph = snapshot.get("graph")
    if (not isinstance(graph, dict) or graph.get("team") != team
            or type(graph.get("schema_version")) is not int or graph["schema_version"] != 1
            or valid_time(graph.get("generated_at")) is None):
        raise ValueError("Invalid roadmap graph. Run sync or show --refresh.")
    return snapshot


def validate_show_filters(config, args):
    if args.release is not None and args.release not in config.releases:
        raise ValueError(f"Unknown release {args.release!r}. See teams/{config.team}/releases.yml for release IDs.")
    if args.epic is not None and not re.fullmatch(r"R-[1-9][0-9]{0,9}", args.epic, re.ASCII):
        raise ValueError("Use the R-n id from the register roadmap.")
    if args.owner is not None and not LOGIN.fullmatch(args.owner):
        raise ValueError(f"Invalid GitHub login: {args.owner!r}")


def pr_actors(pr):
    hygiene = pr["hygiene"] or {}
    return [pr["author"], *(hygiene.get("objectors") or ()),
            *(login for ask in hygiene.get("asks", ()) for login in ask["approvers"])]


def show(config, state, client, args, *, now=None):
    try:
        snapshot = load_snapshot(state, config.team)
    except FileNotFoundError:
        raise ValueError("No developer snapshot found. Run show --refresh.") from None

    owner = args.owner
    if args.mine:
        user = client.get("/user")
        owner = user.get("login") if isinstance(user, dict) else None
        require(isinstance(owner, str) and LOGIN.fullmatch(owner), "Cannot resolve the authenticated GitHub login")
    owner = owner.casefold() if owner else None

    saved = snapshot["graph"]
    stamp, _ = valid_time(saved["generated_at"])
    now = now or clock()
    graph = effective(saved, now)
    warnings = []
    if not args.refresh:
        warnings.append("Showing a cached snapshot. Run show --refresh to update it.")
    if graph["hygiene"]["code"] == "snapshot_old":
        warnings.append("The snapshot is outside its freshness window. Displaying coverage and data as recorded.")
        graph = effective(saved, stamp)

    token = os.environ.get("DASH_ROADMAP_DECISIONS_TOKEN", "")
    connected = bool(re.fullmatch(r"[\x21-\x7e]+", token))
    if not connected:
        warnings.append(REGISTER_NOTICE)
        graph["coverage"].update(dict.fromkeys(ENDPOINTS, False))
        graph["gates"] = {key: unread_gate(gate) for key, gate in graph["gates"].items()}
    release = args.release or graph["release"]["id"]
    gates = {key: gate for key, gate in graph["gates"].items() if gate["release"] == release}
    epics = {key: epic for key, epic in graph["epics"].items()
             if connected and (epic["release"] == release
                               or (release == graph["release"]["id"] and epic["extended"]))}
    prs = {key: pr for key, pr in graph["prs"].items()
           if pr["open"] is True and ((release == graph["release"]["id"] and pr["in_release"] is True)
                                      or (connected and epics.keys() & set(pr["epics"])))}
    if not connected:
        prs = {key: pr | {"epics": [], "blocked_by": []} for key, pr in prs.items()}

    rows = [row for row in actions.prebatch(graph) if row.cls < 3] if connected else []
    selected = {args.epic} if args.epic else epics.keys()
    if args.epic:
        epics = {key: epic for key, epic in epics.items() if key in selected}
        prs = {key: pr for key, pr in prs.items() if selected.intersection(pr["epics"])}
        gates = {key: gate for key, gate in gates.items() if selected.intersection(gate["epics"])}
    release_prs = prs
    if owner:
        prs = {key: pr for key, pr in prs.items() if any(login and login.casefold() == owner for login in pr_actors(pr))}
        rows = [row for row in rows if any(login.casefold() == owner for login in row.actors)]

    def row_epics(row):
        members = {row.epic} | set(row.refs)
        for key in (row.target, *row.refs):
            if key in graph["prs"]:
                members.update(graph["prs"][key]["epics"])
        for kind in ("decisions", "questions", "expectations"):
            members.update(graph[kind].get(row.target, {}).get("epics", ()))
        return epics.keys() & members

    rows = [row for row in rows if row_epics(row) or (not args.epic and (
        row.target in release_prs or release_prs.keys() & set(row.refs) or row.target.removeprefix("gate:") in gates
        or (row.kind == "hygiene" and release == graph["release"]["id"])))]
    if owner:
        linked = {key for pr in prs.values() for key in pr["epics"]}
        linked.update(key for row in rows for key in row_epics(row))
        epics = {key: epic for key, epic in epics.items() if key in linked}

    ranked = actions.order(actions.batch(rows))
    untracked = [key for key, pr in prs.items() if not pr["epics"]] if available("track", graph["coverage"]) else []
    return {"team": config.team, "release": release, "generated_at": graph["generated_at"],
            "coverage": graph["coverage"], "warnings": warnings, "gates": list(gates.values()),
            "epics": list(epics.values()), "actions": [asdict(row) for row in ranked],
            "prs": list(prs.values()), "untracked_prs": untracked}


def display(value):
    return "".join(char if char.isprintable() else " " for char in str(value))


def render_show(view):
    lines = [f"{view['team']} {view['release']} · {view['generated_at']}",
             "Coverage · " + ", ".join(f"{source} {'read' if read else 'unread'}"
                                       for source, read in view["coverage"].items())]
    lines.extend(view["warnings"])
    for gate in view["gates"]:
        lines.append(f"{gate['label']} · {gate['state']} · {gate['target_date'] or 'Date unset'}")
    for epic in view["epics"]:
        work = ", ".join(key for keys in epic["open"].values() for key in keys)
        lines.append(f"{epic['id']} {epic['title']} · {epic['status']} · {work or 'No known open work'}")
    for action in view["actions"]:
        targets = ", ".join(member["target"] for member in action["members"]) or action["target"]
        lines.append(f"P{action['cls']} {action['kind']} {targets} · {', '.join(action['actors'])}")
    untracked = set(view["untracked_prs"])
    for pr in view["prs"]:
        label = " (untracked)" if pr["key"] in untracked else ""
        lines.append(f"{pr['key']} {pr['title']}{label}")
    return "\n".join(map(display, lines))
