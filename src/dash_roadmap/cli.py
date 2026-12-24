
"""Command-line entry point for the Dash Roadmap Manager."""

import argparse
import json
import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

from .bootstrap import bootstrap
from .card import Card, render_card_html, visible_text
from .config import ConfigError, load_team
from .decisions import (
    MAX_RESPONSE_BYTES,
    decode_json,
    parse_anchors,
    parse_decision,
    trusted_origins,
)
from .dev_workflow import (
    COMMANDS,
    add_arguments,
    link_pr,
    load_snapshot,
    move,
    show,
    validate_show_filters,
)
from .digest import (
    DigestModel,
    render,
    render_orca_card,
    render_preview_html,
    render_slack_blocks,
    serialize_card,
    summary,
)
from .drift import (
    DataOnlyLLM,
    DriftError,
    DriftFolderMismatchError,
    DriftSourceMismatchError,
    StaleDriftError,
    active_transcripts,
    clock,
    load_signals,
    load_verified_drift,
    run_drift,
)
from .drive_transcripts import (
    STUB_REASON,
    CalendarError,
    DriveClient,
    DriveError,
    FolderMismatchError,
    GoogleCalendarClient,
    OrcaDriveClient,
    OrcaDriveError,
    SourceMismatchError,
    TooLargeError,
    fetch_transcripts,
    read_cursor,
)
from .github_client import GitHubClient, IncompleteReadError
from .graph import effective, valid_time
from .local_config import SLACK_ORCA_SHAPE, LocalConfigError, checked_id, load_local
from .pr_hygiene import hygiene_degradation_reasons, timestamp
from .repo_guard import scan
from .slack import SlackError, post_digest, post_orca_slack, slack_token
from .state_guard import StateGuard, UnsafeStatePathError, validate_file_id
from .sync import (
    ACTION_COUNTS,
    GRAPH_COUNTS,
    StaleSyncWriteError,
    recompute_snapshot_for_preview,
    sync,
)

# Exit codes: 0 success, 1 failure (no new snapshot for sync), 2 unsafe state path or configuration,
# 3 sync completed and wrote a snapshot but some GitHub or PR Hygiene data was incomplete.
EXIT_PARTIAL = 3
DEFAULT_STATE_DIR = "~/.dash-roadmap"
PREVIEW_DECISIONS = "preview-decisions.json"
RESERVED_STATE_FILES = {"roadmap-state.json", "drift-report.json", "drive-cursor.json", "local.yml",
                        "bootstrap.lock", "drive-transcripts.lock", "sync.lock", PREVIEW_DECISIONS}
OUT_FILE_SUFFIXES = (".md", ".txt")
# Ordered most specific first; `--bot-safe` reports only these codes.
ERROR_CODES = (
    (UnsafeStatePathError, "unsafe_state_path"),
    (LocalConfigError, "local_config_invalid"),
    (ConfigError, "config_invalid"),
    ((FolderMismatchError, DriftFolderMismatchError), "drive_folder_mismatch"),
    ((SourceMismatchError, DriftSourceMismatchError), "source_mismatch"),
    (CalendarError, "calendar_api_error"),
    (OrcaDriveError, "orca_drive_error"),
    (TooLargeError, "drive_too_large"),
    (DriveError, "drive_error"),
    (StaleDriftError, "drift_stale_snapshot"),
    (StaleSyncWriteError, "stale_sync_write"),
    (DriftError, "drift_error"),
    (SlackError, "slack_error"),
    (IncompleteReadError, "github_incomplete_read"),
    (FileNotFoundError, "state_file_missing"),
    (subprocess.CalledProcessError, "git_error"),
    (OSError, "io_error"),
)


def error_code(exc):
    return next((code for kind, code in ERROR_CODES if isinstance(exc, kind)), "invalid_data")


class InvalidArgumentsError(Exception):
    """Argument parsing failed in `--bot-safe` mode."""


class BotSafeParser(argparse.ArgumentParser):
    """Raises instead of printing usage to stderr; subparsers inherit this class."""

    def error(self, message):
        raise InvalidArgumentsError()


def parser(bot_safe=False):
    command = (BotSafeParser if bot_safe else argparse.ArgumentParser)(prog="dash-roadmap", allow_abbrev=False)
    commands = command.add_subparsers(dest="command", required=True)
    options = {}
    for name, help_ in ({
        "bootstrap": "Plan canonical Project fields, milestones, and epics",
        "sync": "Write a roadmap snapshot from GitHub and PR Hygiene",
        "digest": "Render a local snapshot",
        "fetch-transcripts": "Mirror new meeting transcripts from the private Google Drive folder, "
                             "Google Docs attached to matching Calendar events, and Drive search",
        "drift": "Verify evidence-grounded drift findings against the local snapshot",
    } | COMMANDS).items():
        sub = commands.add_parser(name, help=help_, allow_abbrev=False)
        sub.add_argument("--team", required=True)
        sub.add_argument("--state-dir", default=None)
        sub.add_argument("--bot-safe", action="store_true",
                         help="Print only fixed status/error codes and integer counts; keep stderr empty")
        options[name] = sub
    add_arguments(options)
    for name in ("bootstrap", "sync"):
        options[name].add_argument("--apply", action="store_true", help="Enable the requested GitHub mutations")
    options["bootstrap"].add_argument("--archive-plan", help="Reviewed JSON plan inside the team state directory")
    options["bootstrap"].add_argument("--write-archive-plan", metavar="FILE",
                                      help="Write a JSON candidate plan under the team's backups directory")
    options["bootstrap"].add_argument("--update-due-dates", action="store_true")
    options["sync"].add_argument("--sync-project", action="store_true")
    options["digest"].add_argument("--format", choices=("slack", "markdown", "json"),
                                   help="Output format (default: slack, or markdown with --out-file)")
    options["digest"].add_argument("--card", choices=("v1", "v2"), default="v1")
    options["digest"].add_argument("--include-drift", action="store_true",
                                   help="Add re-verified findings from drift-report.json")
    delivery = options["digest"].add_mutually_exclusive_group()
    delivery.add_argument("--summary-only", action="store_true",
                          help="Print only a status code and integer counts (no untrusted text)")
    delivery.add_argument("--post-slack", action="store_true",
                          help="Post the Slack digest to slack.channel_id and print only delivery status")
    delivery.add_argument("--out-file", metavar="FILENAME",
                          help="Write the rendered digest to FILENAME (.md or .txt) in the team state directory "
                               "and print only its status and size")
    delivery.add_argument("--post-orca-slack", action="store_true",
                          help="Post a card and evidence thread to the configured Orca Slack target")
    delivery.add_argument("--card-file", metavar="FILENAME", help="Write an Orca card JSON file")
    delivery.add_argument("--slack-blocks-file", metavar="FILENAME", help="Write offline native Slack parent and replies")
    options["digest"].add_argument("--evidence-file", metavar="FILENAME", help="Write the evidence thread Markdown")
    options["digest"].add_argument("--preview-html", metavar="FILENAME", help="Write an offline HTML preview")
    options["digest"].add_argument("--orca-target", help="Override the Orca Slack target for a human run")
    options["fetch-transcripts"].add_argument("--dry-run", action="store_true",
                                              help="Count files to fetch without downloading or moving the cursor")
    options["fetch-transcripts"].add_argument("--reset-cursor", action="store_true",
                                              help="Discard the cursor and fetched-file list, e.g. after a source change")
    options["drift"].add_argument("--input-report", metavar="FILE",
                                  help="Verify a candidate JSON report inside the team state directory "
                                       "instead of calling the LLM API")
    options["drift"].add_argument("--dry-run", action="store_true", help="Verify without writing drift-report.json")
    check = commands.add_parser("check-repo", help="Scan Git objects for private runtime data", allow_abbrev=False)
    mode = check.add_mutually_exclusive_group(required=True)
    for name in ("staged", "pre-push", "tracked"):
        mode.add_argument(f"--{name}", dest="mode", action="store_const", const=name)
    check.add_argument("remote", nargs="*", help=argparse.SUPPRESS)
    return command


def config_root():
    # Support invocations from anywhere inside the roadmap checkout.
    try:
        top = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], stderr=subprocess.DEVNULL,
                                      text=True).strip()
    except subprocess.CalledProcessError:
        return Path.cwd()
    return Path(top)


def output(result):
    print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=True, indent=2))


def bot_safe_supported(args):
    if args.command == "digest":
        if args.card == "v2":
            return (args.preview_html is None and args.slack_blocks_file is None
                    and (args.summary_only or args.post_slack))
        return (args.preview_html is None and args.evidence_file is None and args.slack_blocks_file is None
                and (args.summary_only or args.post_slack or args.post_orca_slack or args.out_file is not None))
    if args.command == "sync":
        return not args.sync_project
    return args.command in {"fetch-transcripts", "drift"}


def sync_summary(result):
    decisions = result.get("decisions", {})
    partial = bool(hygiene_degradation_reasons(result))
    return {"team": result["team"], "status": "partial" if partial else "complete",
            **{key: result.get(key, default) for key, default in GRAPH_COUNTS.items()},
            **{key: result[key] for key in ("open_prs", "linked_prs", "unmapped_prs", "unknown_prs", "epics")},
            "github_read_errors": len(result["github_read_errors"]),
            "decisions_available": decisions.get("available") is True,
            "decisions_open": decisions.get("open_count", 0),
            "decisions_active_blocking": decisions.get("active_blocking_count", 0),
            "epics_overdue": result.get("epics_overdue", 0), "epics_changed": result.get("epics_changed", 0)}


def digest_artifacts(args, command):
    posting = args.post_slack or args.post_orca_slack
    if args.orca_target is not None and not args.post_orca_slack:
        command.error("--orca-target requires --post-orca-slack")
    if args.preview_html is not None and (posting or args.summary_only
                                          or (args.card == "v1" and args.slack_blocks_file)):
        command.error("--preview-html requires offline Orca artifact mode")
    if args.preview_html is not None or args.slack_blocks_file is not None:
        if not args.state_dir:
            raise UnsafeStatePathError("Offline preview requires an explicit isolated --state-dir")
        live = Path(DEFAULT_STATE_DIR).expanduser().resolve()
        preview = Path(args.state_dir).expanduser().resolve()
        if Path(str(preview).casefold()).is_relative_to(Path(str(live).casefold())):
            raise UnsafeStatePathError("Offline preview requires an isolated state root")
    if args.evidence_file is not None and not any(
            option is not None for option in (args.out_file, args.card_file, args.preview_html)):
        command.error("--evidence-file requires --out-file, --card-file, or --preview-html")
    if posting and args.format not in (None, "slack"):
        command.error("Slack posting uses the Slack format")
    if args.out_file is not None and args.format == "json":
        command.error("--out-file writes the markdown or slack format")
    artifacts = {}
    seen = set(RESERVED_STATE_FILES)
    for key, suffixes in (("out_file", OUT_FILE_SUFFIXES), ("card_file", (".json",)),
                          ("evidence_file", OUT_FILE_SUFFIXES), ("preview_html", (".html",)),
                          ("slack_blocks_file", (".json",))):
        name = getattr(args, key)
        if name is None:
            continue
        validate_file_id(name)
        if name.startswith(".") or not name.casefold().endswith(suffixes) or name.casefold() in seen:
            raise UnsafeStatePathError("Invalid or conflicting digest artifact filename")
        seen.add(name.casefold())
        artifacts[key] = name
    return artifacts


def preview_snapshot(snapshot, config, state):
    """Read an optional static Decisions fixture from the isolated state root."""
    try:
        raw = state.read_bytes(PREVIEW_DECISIONS, limit=MAX_RESPONSE_BYTES)
    except FileNotFoundError:
        if "board_freshness" in snapshot:
            return snapshot
        result = {"available": False, "anchors_available": False, "items": [],
                  "error": "decisions_unconfigured" if config.decisions["enabled"] else "decisions_disabled"}
    else:
        origin = config.decisions["base_url"]
        if origin not in trusted_origins(os.environ) or not config.decisions["enabled"]:
            raise ConfigError("Preview decisions require an enabled, trusted Decisions origin")
        fixture = decode_json(raw)
        if (not isinstance(fixture, dict) or fixture.keys() != {"fetched_at", "items", "roadmap"}
                or not isinstance(fixture["items"], list)):
            raise ValueError("Invalid preview decisions fixture")
        timestamp(fixture["fetched_at"])
        items = {}
        for view in fixture["items"]:
            item = parse_decision(view, origin)
            if item is not None:
                if item["id"] in items:
                    raise ValueError("Duplicate preview decision")
                items[item["id"]] = item
        for identifier, anchors in parse_anchors(fixture["roadmap"], items).items():
            items[identifier]["anchors"] = sorted(anchors)
        result = {"available": True, "anchors_available": True, "source": "preview_fixture",
                  "fetched_at": fixture["fetched_at"], "base_url": origin, "error": None,
                  "items": list(items.values())}
    return recompute_snapshot_for_preview(snapshot, config, result)


def digest_drift(args, snapshot, state, local):
    if not args.include_drift:
        return None, {}
    if args.preview_html or args.slack_blocks_file:
        cursor = read_cursor(state, args.team)
        folder = cursor["folder_id"] if cursor else None
        fingerprint = cursor["source_fingerprint"] if cursor else None
    else:
        folder, fingerprint = local.drive_folder, local.source_fingerprint
    drift = load_verified_drift(snapshot, state, folder, fingerprint)
    return drift, active_transcripts(state, args.team, folder, fingerprint) if drift.findings else {}


def run_digest(args, config, state, artifacts, command, emit):
    if args.card == "v2":
        return run_card(args, config, state, artifacts, emit)
    snapshot = load_snapshot(state, args.team, config)
    offline = bool(args.preview_html or args.slack_blocks_file)
    if offline:
        snapshot = preview_snapshot(snapshot, config, state)
    local = (load_local(state) if args.post_slack or args.post_orca_slack or (args.include_drift and not offline) else None)
    target = None
    if args.post_orca_slack:
        if args.bot_safe and args.orca_target is not None and args.orca_target != local.slack_orca_target:
            command.error("--bot-safe requires the configured Orca Slack target")
        target = checked_id(args.orca_target or local.slack_orca_target, SLACK_ORCA_SHAPE,
                            "slack.orca_target", "local configuration")
    drift, active_files = digest_drift(args, snapshot, state, local)
    counts = summary(snapshot, drift)
    if args.summary_only:
        emit(counts)
        return 0

    model = DigestModel(snapshot, config, drift, active_files)
    contents = {}
    if args.post_slack or args.slack_blocks_file:
        parent, replies = render_slack_blocks(model)
        if args.post_slack:
            result = post_digest(parent, local.require_slack_channel(), slack_token(), replies)
            emit(result)
            return int(not result["ok"])
        contents["slack_blocks_file"] = serialize_card({"parent": parent, "replies": replies})
    if args.post_orca_slack or args.card_file or args.evidence_file or args.preview_html:
        card, packed = render_orca_card(model)
        evidence = packed.chunks[0] if packed.chunks else ""
        if args.post_orca_slack:
            result = post_orca_slack(state, target, card, evidence)
            status = counts["status"] if result["ok"] else "partial" if result["main_posted"] else "failed"
            emit({"team": config.team, "status": status, "warnings_count": counts["warnings_count"], **result})
            return int(not result["ok"])
        contents = {"card_file": serialize_card(card), "evidence_file": evidence}
        if args.preview_html:
            contents["preview_html"] = render_preview_html(card, evidence)
    if args.out_file or not artifacts:
        format_ = args.format or ("markdown" if args.out_file is not None else "slack")
        text = render(snapshot, format_, dashboard_url=config.pr_hygiene["dashboard_url"], drift=drift)
        if not artifacts:
            output(text)
            return 0
        contents["out_file"] = text + "\n"
        if len(artifacts) == 1:
            emit_fields = {"out_file": args.out_file, "chars": len(text)}
        else:
            emit_fields = artifacts
    else:
        emit_fields = artifacts

    for name in artifacts.values():
        with suppress(FileNotFoundError), state.open_regular(name):
            pass
    for key, name in artifacts.items():
        state.write_text(name, contents[key])
    emit({"team": config.team, "status": counts["status"], "warnings_count": counts["warnings_count"], **emit_fields})
    return 0


def run_card(args, config, state, artifacts, emit):
    snapshot = state.read_json("roadmap-state.json")
    graph = snapshot.get("graph") if isinstance(snapshot, dict) else None
    if (not isinstance(graph, dict) or graph.get("team") != config.team
            or snapshot.get("team", config.team) != config.team
            or type(graph.get("schema_version")) is not int or graph["schema_version"] != 1):
        output({"ok": False, "error_code": "invalid_data"})
        return 1
    stamp = valid_time(graph.get("generated_at"))
    if stamp is None:
        output({"ok": False, "error_code": "invalid_data"})
        return 1
    now = clock() if args.post_slack or args.summary_only else stamp[0]
    graph = effective(graph, now)
    local = load_local(state) if args.post_slack or (args.summary_only and args.include_drift) else None
    signal_set, active_files = None, {}
    if args.include_drift:
        if local is None:
            cursor = read_cursor(state, args.team)
            folder = cursor["folder_id"] if cursor else None
            fingerprint = cursor["source_fingerprint"] if cursor else None
        else:
            folder, fingerprint = local.drive_folder, local.source_fingerprint
        # Legacy citations can use the original snapshot fields when present.
        source = {"epics": [], "unmapped_prs": [], **snapshot,
                  "team": graph["team"], "generated_at": graph["generated_at"]}
        signal_set = load_signals(source, state, folder, fingerprint, graph)
        if signal_set.signals:
            active_files = active_transcripts(state, args.team, folder, fingerprint)
    card = Card(graph, config, now, signal_set, active_files)
    counts = card.counts(signal_set)
    if args.summary_only:
        emit(counts)
        return 0

    parent, replies, urls = card.build()
    if args.post_slack:
        result = post_digest(parent, local.require_slack_channel(), slack_token(), replies)
        if result.pop("ok"):
            emit(counts | result)
            return 0
        emit(counts | result | {"ok": False})
        return 1
    if not artifacts:
        output(visible_text(parent, urls))
        return 0

    contents = {}
    if args.slack_blocks_file:
        contents["slack_blocks_file"] = serialize_card({"parent": parent, "replies": replies})
    if args.preview_html:
        contents["preview_html"] = render_card_html(parent, replies, urls)
    for name in artifacts.values():
        with suppress(FileNotFoundError), state.open_regular(name):
            pass
    for key, name in artifacts.items():
        state.write_text(name, contents[key])
    emit(counts | {"artifacts": len(artifacts)})
    return 0


def main(argv=None):
    raw = sys.argv[1:] if argv is None else list(argv)
    bot_safe_requested = "--bot-safe" in raw
    if bot_safe_requested and next((arg for arg in raw if arg != "--bot-safe"), None) in COMMANDS:
        output({"ok": False, "error_code": "bot_safe_command_refused"})
        return 2
    command = parser(bot_safe=bot_safe_requested)
    try:
        args = command.parse_args(raw)
    except InvalidArgumentsError:
        output({"ok": False, "error_code": "invalid_arguments"})
        return 2
    bot_safe = getattr(args, "bot_safe", False)

    def emit(result):
        output({"ok": True, **result} if bot_safe else result)

    def fail(exc, code):
        if bot_safe:
            output({"ok": False, "error_code": error_code(exc)})
        else:
            print(f"dash-roadmap: {exc}", file=sys.stderr)
        return code

    if args.command == "digest" and args.card == "v2" and (
            args.post_orca_slack or any(getattr(args, name) is not None for name in
                                       ("card_file", "evidence_file", "out_file", "format", "orca_target"))):
        output({"ok": False, "error_code": "invalid_arguments"})
        return 2
    if bot_safe and not bot_safe_supported(args):
        output({"ok": False, "error_code": "bot_safe_unsupported"})
        return 2
    try:
        if args.command == "check-repo":
            if len(args.remote) > 2 or (args.remote and args.mode != "pre-push"):
                command.error("Remote arguments are only accepted for a pre-push hook")
            remote = args.remote[-1] if args.remote else None
            problems = scan(args.mode, remote, sys.stdin if args.mode == "pre-push" else ())
            for path, reason in problems:
                print(f"{path!a}: {reason}", file=sys.stderr)
            if not problems:
                print("CLEAN")
            return int(bool(problems))

        artifacts = digest_artifacts(args, command) if args.command == "digest" else {}
        state = StateGuard(args.state_dir or os.environ.get("DASH_ROADMAP_STATE_DIR", DEFAULT_STATE_DIR), args.team)
        state.validate()
        # The developer skill invokes this CLI with uv --project from another repository.
        source_root = Path(__file__).resolve().parents[2]
        root = source_root if args.command in COMMANDS and (source_root / "teams").is_dir() else config_root()
        config = load_team(args.team, root)
        if args.command == "bootstrap":
            if args.archive_plan and not args.apply:
                command.error("--archive-plan requires --apply")
            result = bootstrap(config, state, GitHubClient(allow_writes=args.apply), apply=args.apply,
                               reviewed_path=args.archive_plan, write_plan=args.write_archive_plan,
                               update_due_dates=args.update_due_dates)
            output(result)
        elif args.command == "sync":
            if args.apply and not args.sync_project:
                command.error("sync --apply requires --sync-project")
            result = sync(config, state, GitHubClient(allow_writes=args.apply),
                          sync_project=args.sync_project, apply=args.apply)
            counts = sync_summary(result)
            if bot_safe:
                emit(counts | {key: result.get(key, 0) for key in ACTION_COUNTS})
            else:
                emit({key: value for key, value in result.items() if key not in GRAPH_COUNTS and key not in ACTION_COUNTS})
            return EXIT_PARTIAL if counts["status"] == "partial" else 0
        elif args.command == "show":
            validate_show_filters(config, args)
            client = GitHubClient()
            status = sync_summary(sync(config, state, client))["status"] if args.refresh else None
            output(show(config, state, client, args))
            return EXIT_PARTIAL if status == "partial" else 0
        elif args.command == "link-pr":
            output(link_pr(config, state, GitHubClient(allow_writes=args.apply), args))
        elif args.command == "move":
            output(move(config, GitHubClient(allow_writes=args.apply), args))
        elif args.command == "fetch-transcripts":
            local = load_local(state)
            calendar = GoogleCalendarClient() if local.calendar is not None else None
            search = OrcaDriveClient(local.drive_search.account) if local.drive_search is not None else None
            report = fetch_transcripts(state, local, DriveClient(), calendar_client=calendar, search_client=search,
                                       dry_run=args.dry_run, reset_cursor=args.reset_cursor)
            # File names and event titles are untrusted Google text, so only counts reach stdout.
            emit({"team": report["team"], "status": "ok", "dry_run": report["dry_run"],
                    "listed": report["listed"], "already_processed": report["already_processed"],
                    **{key: len(report[key]) for key in ("fetched", "would_fetch", "skipped")},
                    "skipped_stubs": sum(row["reason"] == STUB_REASON for row in report["skipped"]),
                    **{key: report[key] for key in ("calendar_events", "calendar_docs", "search_files")
                       if key in report},
                    "last_modified_time": report["last_modified_time"]})
        elif args.command == "drift":
            snapshot = load_snapshot(state, args.team, config)
            local = load_local(state)
            llm = None if args.input_report else DataOnlyLLM.from_env()
            result = run_drift(snapshot, state, folder=local.drive_folder, fingerprint=local.source_fingerprint,
                               input_report=args.input_report, llm=llm, dry_run=args.dry_run)
            # Rejection reasons can quote model output; they stay in drift-report.json.
            rejected = len(result["rejected_findings"])
            emit({"team": result["team"], "status": "rejected_findings" if rejected else "ok",
                    "dry_run": result["dry_run"], "written": result["written"],
                    "findings": result["findings"], "rejected_findings": rejected,
                    **({"annotations_dropped": result["annotations_dropped"]} if bot_safe else {})})
        else:
            return run_digest(args, config, state, artifacts, command, emit)
        return 0
    except (UnsafeStatePathError, ConfigError) as exc:
        return fail(exc, 2)
    except InvalidArgumentsError:
        output({"ok": False, "error_code": "invalid_arguments"})
        return 2
    except (IncompleteReadError, OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        return fail(exc, 1)
    except Exception:
        if not bot_safe:
            raise
        # Never let a traceback (which may quote remote data) reach a bot.
        output({"ok": False, "error_code": "unexpected_error"})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
