
"""Command-line entry point for the Dash Roadmap Manager."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from .bootstrap import bootstrap
from .config import ConfigError, load_team
from .dev_workflow import (
    COMMANDS,
    add_arguments,
    link_pr,
    load_snapshot,
    move,
    show,
    validate_show_filters,
)
from .digest import render, summary
from .drift import (
    DataOnlyLLM,
    DriftError,
    DriftFolderMismatchError,
    DriftSourceMismatchError,
    StaleDriftError,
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
)
from .github_client import GitHubClient, IncompleteReadError
from .local_config import LocalConfigError, load_local
from .pr_hygiene import hygiene_degradation_reasons
from .repo_guard import scan
from .slack import SlackError, post_digest, slack_token
from .state_guard import StateGuard, UnsafeStatePathError, validate_file_id
from .sync import StaleSyncWriteError, sync

# Exit codes: 0 success, 1 failure (no new snapshot for sync), 2 unsafe state path or configuration,
# 3 sync completed and wrote a snapshot but some GitHub or PR Hygiene data was incomplete.
EXIT_PARTIAL = 3
# `digest --out-file` writes only these text files, so it can never replace a state file.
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
        sub.add_argument("--state-dir", default=os.environ.get("DASH_ROADMAP_STATE_DIR", "~/.dash-roadmap"))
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
        return args.summary_only or args.post_slack or args.out_file is not None
    if args.command == "sync":
        return not args.sync_project
    return args.command in {"fetch-transcripts", "drift"}


def sync_summary(result):
    decisions = result.get("decisions", {})
    partial = bool(hygiene_degradation_reasons(result))
    return {"team": result["team"], "status": "partial" if partial else "complete",
            **{key: result[key] for key in ("open_prs", "linked_prs", "unmapped_prs", "unknown_prs", "epics")},
            "github_read_errors": len(result["github_read_errors"]),
            "decisions_available": decisions.get("available") is True,
            "decisions_open": decisions.get("open_count", 0),
            "decisions_active_blocking": decisions.get("active_blocking_count", 0),
            "epics_overdue": result.get("epics_overdue", 0), "epics_changed": result.get("epics_changed", 0)}


def out_file_name(value):
    """A plain `.md` or `.txt` filename directly inside the team root; never a path or a hidden file."""
    name = validate_file_id(value)
    if name.startswith(".") or not name.lower().endswith(OUT_FILE_SUFFIXES):
        raise UnsafeStatePathError("--out-file must be a plain .md or .txt filename")
    return name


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

        state = StateGuard(args.state_dir, args.team)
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
            emit(counts if bot_safe else result)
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
                    "findings": result["findings"], "rejected_findings": rejected})
        else:
            format_ = args.format or ("markdown" if args.out_file is not None else "slack")
            if args.post_slack and format_ != "slack":
                command.error("--post-slack sends the Slack format")
            if args.out_file is not None and format_ == "json":
                command.error("--out-file writes the markdown or slack format")
            out_file = out_file_name(args.out_file) if args.out_file is not None else None
            snapshot = load_snapshot(state, args.team, config)
            local = load_local(state) if args.include_drift or args.post_slack else None
            drift = (load_verified_drift(snapshot, state, local.drive_folder, local.source_fingerprint)
                     if args.include_drift else None)
            dashboard = config.pr_hygiene["dashboard_url"]
            if args.summary_only:
                emit(summary(snapshot, drift))
            elif args.post_slack:
                channel = local.require_slack_channel()
                payload = render(snapshot, "json", dashboard_url=dashboard, drift=drift)
                emit(post_digest(payload, channel, slack_token()))
            elif out_file is not None:
                text = render(snapshot, format_, dashboard_url=dashboard, drift=drift)
                counts = summary(snapshot, drift)
                state.write_text(out_file, text + "\n")
                # The digest quotes untrusted titles and drift prose, so only its size is reported.
                emit({"team": counts["team"], "status": counts["status"], "chars": len(text),
                      "out_file": out_file, "warnings_count": counts["warnings_count"]})
            else:
                output(render(snapshot, format_, dashboard_url=dashboard, drift=drift))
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
