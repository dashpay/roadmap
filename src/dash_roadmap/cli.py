
"""Command-line entry point for the Dash Roadmap Manager."""

import argparse
import json
import os
import subprocess
import sys
from contextlib import suppress
from datetime import UTC
from pathlib import Path

from .card import Card, render_card_html, visible_text
from .config import ConfigError, load_team
from .dev_workflow import (
    add_arguments,
    developer_state_dir,
    load_snapshot,
    render_show,
    show,
    validate_show_filters,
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
from .local_config import LocalConfigError, load_local
from .pr_hygiene import isoformat
from .repo_guard import scan
from .slack import SlackError, post_digest, slack_token
from .state_guard import StateGuard, UnsafeStatePathError, validate_file_id
from .sync import ACTION_COUNTS, GRAPH_COUNTS, StaleSyncWriteError, sync

# Exit codes: 0 success, 1 failure (no new snapshot for sync), 2 unsafe state path or configuration,
# 3 sync wrote a snapshot with incomplete inputs or an unavailable graph.
EXIT_PARTIAL = 3
DEFAULT_STATE_DIR = "~/.dash-roadmap"
RESERVED_STATE_FILES = {"roadmap-state.json", "drift-report.json", "drive-cursor.json", "local.yml",
                        "bootstrap.lock", "drive-transcripts.lock", "sync.lock", "preview-decisions.json"}
DELIVERY_DIR = "delivery"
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
    for name, help_ in {
        "sync": "Write a roadmap snapshot from GitHub and PR Hygiene",
        "digest": "Render a local snapshot",
        "fetch-transcripts": "Mirror new meeting transcripts from the private Google Drive folder, "
                             "Google Docs attached to matching Calendar events, and Drive search",
        "drift": "Verify evidence-grounded drift findings against the local snapshot",
        "show": "Show release gates, epics, and developer queues",
    }.items():
        sub = commands.add_parser(name, help=help_, allow_abbrev=False)
        sub.add_argument("--team", required=True)
        sub.add_argument("--state-dir", default=None)
        sub.add_argument("--bot-safe", action="store_true",
                         help="Print only fixed status/error codes and integer counts; keep stderr empty")
        options[name] = sub
    add_arguments(options["show"])
    options["digest"].add_argument("--include-drift", action="store_true",
                                   help="Add re-verified findings from drift-report.json")
    delivery = options["digest"].add_mutually_exclusive_group()
    delivery.add_argument("--summary-only", action="store_true",
                          help="Print only a status code and integer counts (no untrusted text)")
    delivery.add_argument("--post-slack", action="store_true",
                          help="Post the Slack digest to slack.channel_id and print only delivery status")
    delivery.add_argument("--slack-blocks-file", metavar="FILENAME", help="Write offline native Slack parent and replies")
    options["digest"].add_argument("--preview-html", metavar="FILENAME", help="Write an offline HTML preview")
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
        return (args.preview_html is None and args.slack_blocks_file is None
                and (args.summary_only or args.post_slack))
    return args.command in {"sync", "fetch-transcripts", "drift"}


def sync_summary(result):
    return {"team": result["team"], "status": result["status"], "open_prs": result["open_prs"],
            "unknown_prs": result["unknown_prs"], "github_read_errors": len(result["github_read_errors"]),
            **{key: result[key] for key in ("release_prs", "pr_hygiene_code", "pr_hygiene_age_minutes")},
            **{key: result[key] for key in (*GRAPH_COUNTS, *ACTION_COUNTS)}}


def digest_artifacts(args, command):
    if args.preview_html is not None and (args.post_slack or args.summary_only):
        command.error("--preview-html requires an offline digest")
    if args.preview_html is not None or args.slack_blocks_file is not None:
        if not args.state_dir:
            raise UnsafeStatePathError("Offline preview requires an explicit isolated --state-dir")
        live = Path(DEFAULT_STATE_DIR).expanduser().resolve()
        preview = Path(args.state_dir).expanduser().resolve()
        if Path(str(preview).casefold()).is_relative_to(Path(str(live).casefold())):
            raise UnsafeStatePathError("Offline preview requires an isolated state root")
    artifacts = {}
    seen = set(RESERVED_STATE_FILES)
    for key, suffixes in (("preview_html", (".html",)), ("slack_blocks_file", (".json",))):
        name = getattr(args, key)
        if name is None:
            continue
        validate_file_id(name)
        if name.startswith(".") or not name.casefold().endswith(suffixes) or name.casefold() in seen:
            raise UnsafeStatePathError("Invalid or conflicting digest artifact filename")
        seen.add(name.casefold())
        artifacts[key] = name
    return artifacts


class DeliveryAlreadyAttempted(ValueError):
    """A delivery claim already exists for the current UTC date."""


def deliver_card(state, parent, channel, token, replies):
    claim = None
    marker = None
    outcome = "uncertain"

    def claim_day():
        nonlocal claim, marker
        with state.lock("sync.lock"):
            now = clock().astimezone(UTC)
            filename = f"{now.date()}.json"
            if filename in state.list_dir(DELIVERY_DIR):
                raise DeliveryAlreadyAttempted
            claim = f"{DELIVERY_DIR}/{filename}"
            marker = {"attempted_at": isoformat(now), "outcome": "uncertain"}
            state.write_json(claim, marker)
            with suppress(OSError):
                state.prune_history(keep=30, subdir=DELIVERY_DIR, protected=filename)

    try:
        result = post_digest(parent, channel, token, replies, before_send=claim_day)
        outcome = "delivered" if result["ok"] else "partial"
        return result
    finally:
        if marker is not None and outcome != "uncertain":
            # The existing claim still prevents a retry if recording the outcome fails.
            with suppress(OSError, ValueError), state.lock("sync.lock"):
                if state.read_json(claim) == marker:
                    state.write_json(claim, marker | {"outcome": outcome})


def run_card(args, config, state, artifacts, emit):
    snapshot = load_snapshot(state, config.team)
    graph = snapshot["graph"]
    offline = bool(artifacts)
    now = valid_time(graph["generated_at"])[0] if offline else clock()
    graph = effective(graph, now)
    local = load_local(state) if args.post_slack or (args.include_drift and not offline) else None
    signal_set, active_files = None, {}
    if args.include_drift:
        if local is None:
            cursor = read_cursor(state, args.team)
            folder = cursor["folder_id"] if cursor else None
            fingerprint = cursor["source_fingerprint"] if cursor else None
        else:
            folder, fingerprint = local.drive_folder, local.source_fingerprint
        signal_set = load_signals(snapshot, state, folder, fingerprint, graph)
        if signal_set.signals:
            active_files = active_transcripts(state, args.team, folder, fingerprint)
    card = Card(graph, config, now, signal_set, active_files, qa=snapshot.get("qa"))
    counts = card.counts(signal_set)
    if args.summary_only:
        emit(counts)
        return 0

    parent, replies, urls = card.build()
    if args.post_slack:
        try:
            result = deliver_card(state, parent, local.require_slack_channel(), slack_token(), replies)
        except DeliveryAlreadyAttempted:
            output({"ok": False, "error_code": "delivery_already_attempted"})
            return 1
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
        contents["slack_blocks_file"] = json.dumps({"parent": parent, "replies": replies}, ensure_ascii=False)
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
    if bot_safe_requested and next((arg for arg in raw if arg != "--bot-safe"), None) == "show":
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

        artifacts = digest_artifacts(args, command) if args.command == "digest" else {}
        root_dir = (developer_state_dir(args.state_dir, DEFAULT_STATE_DIR) if args.command == "show"
                    else args.state_dir or os.environ.get("DASH_ROADMAP_STATE_DIR", DEFAULT_STATE_DIR))
        state = StateGuard(root_dir, args.team)
        state.validate()
        # The developer skill invokes this CLI with uv --project from another repository.
        source_root = Path(__file__).resolve().parents[2]
        root = source_root if args.command == "show" and (source_root / "teams").is_dir() else config_root()
        config = load_team(args.team, root)
        if args.command == "sync":
            result = sync(config, state, GitHubClient())
            emit(sync_summary(result) if bot_safe else result)
            return EXIT_PARTIAL if result["status"] == "partial" else 0
        elif args.command == "show":
            validate_show_filters(config, args)
            client = GitHubClient()
            result = sync(config, state, client) if args.refresh else None
            view = show(config, state, client, args, now=clock())
            output(view if args.format == "json" else render_show(view))
            if args.refresh and (result["status"] == "partial" or not view["coverage"]["roadmap"]
                                 or not view["coverage"]["decisions"]):
                return EXIT_PARTIAL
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
                    **{key: report.get(key, 0) for key in ("calendar_events", "calendar_docs", "search_files")
                       if bot_safe or key in report},
                    "last_modified_time": report["last_modified_time"]})
        elif args.command == "drift":
            snapshot = load_snapshot(state, args.team)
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
            return run_card(args, config, state, artifacts, emit)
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
