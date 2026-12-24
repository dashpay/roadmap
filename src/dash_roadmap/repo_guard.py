
"""Scan Git objects so the guard sees the exact bytes Git would publish."""

import os
import re
import subprocess
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

FORBIDDEN_DIRS = {"state", "transcripts", "summaries", "history", "graph-history", "backups", "outbox", "delivery"}
FORBIDDEN_FILES = (
    "local.yml", "*.local.yml", "roadmap-state.json", "drive-cursor.json", "drift-report.json",
    "latest-card.json", "latest-evidence.md", "latest-preview.html", "*.card.json", "*.preview.html",
    "latest-slack-blocks.json", "*.slack-blocks.json", "preview-decisions.json", "*.vtt", "*.srt", "*.bak", "*.sqlite*", ".env*",
)
SLACK_ID = re.compile(rb"\b[CGUDW](?=[A-Z0-9]*[0-9])[A-Z0-9]{8,}\b")
SLACK_FIXTURES = {"tests/fixtures/synthetic-slack-ids.txt"}
EMAIL_LOCAL = rb"[A-Za-z0-9.!#$%&'*+/=?^_\x60{|}~-]"
EMAIL = re.compile(rb"(?<!" + EMAIL_LOCAL + rb")" + EMAIL_LOCAL + rb"+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
DRIVE = re.compile(
    rb"""(?im)(?<![\w-])(?:drive_folder_id|folder_id)["']?[ \t]*[:=][ \t]*"""
    rb"""(?:"([^"\r\n]*)"|'([^'\r\n]*)'|((?!>[1-9+-]*[ \t]*(?:#|\r?$))[A-Za-z0-9_.<>{}\x24-]+))"""
)
# Sequence values are indented beyond the key, including the dash and its following space.
DRIVE_MULTILINE = re.compile(
    rb"""(?im)^(?P<indent> *)(?:-(?P<gap> +))?["']?(?:drive_folder_id|folder_id)["']?[ \t]*:[ \t]*"""
    rb"""(?:[|>](?:[1-9][+-]?|[+-][1-9]?)?[ \t]*)?(?:#[^\r\n]*)?\r?\n"""
    rb"""(?P<value>(?:(?P=indent)(?(gap)[ ](?P=gap)) +[^\r\n]*(?:\r?\n|$)|[ \t]*\r?\n)+)"""
)
DRIVE_URL = re.compile(
    rb"\bdrive\.google\.com/(?:drive/(?:u/\d+/)?folders/|open\?id=|file/d/)[A-Za-z0-9_-]{10,}",
    re.IGNORECASE,
)
# Links to a specific Google Doc, such as a meeting transcript attached to a Calendar event.
DOCS_URL = re.compile(rb"\bdocs\.google\.com/document/(?:u/\d+/)?d/[A-Za-z0-9_-]{10,}", re.IGNORECASE)
# Exact template literals documented in docs/DASHPM_SETUP.md; any other REPLACE_WITH_ value is a binding.
TEMPLATE_PLACEHOLDERS = (rb"REPLACE_WITH_(?:DRIVE_FOLDER_ID|SLACK_CHANNEL_ID|SLACK_USER_ID|WORKSPACE_EMAIL|"
                         rb"CALENDAR_ID|MEETING_TITLE|RECURRING_EVENT_ID)")
# `primary` names the token owner's own calendar and identifies nobody.
PLACEHOLDER = re.compile(
    rb"(?:\.\.\.|null|none|placeholder|primary|<[^>]+>|\$\{[^}]+\}|\$[A-Za-z_][A-Za-z0-9_]*|"
    + TEMPLATE_PLACEHOLDERS + rb")",
    re.IGNORECASE,
)
ENV_VALUE = rb"""(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([^\s"'\x60,;]+))"""
ENV_NAMES = rb"DASH_ROADMAP_(?:DRIVE_FOLDER_ID|SLACK_CHANNEL_ID|CALENDAR_ID)"
ENV_BINDINGS = (
    # Shell, dotenv, YAML, and JSON assignments.
    re.compile(rb"""(?<![\w-])""" + ENV_NAMES + rb"""["']?[ \t]*[:=][ \t]*""" + ENV_VALUE),
    # fish: set -gx NAME value
    re.compile(rb"""(?<![\w-])set(?:[ \t]+-[A-Za-z]+)+[ \t]+""" + ENV_NAMES + rb"""[ \t]+""" + ENV_VALUE),
)
TOKEN = re.compile(
    rb"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    rb"xox[aboprs]-[A-Za-z0-9-]{10,}|AIza[A-Za-z0-9_-]{35}|"
    rb"(?:AKIA|ASIA)[A-Z0-9]{16})\b|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


@dataclass(frozen=True)
class Entry:
    path: str
    mode: str
    oid: str


def git(*args, **kwargs):
    return subprocess.run(["git", *args], check=True, stdout=subprocess.PIPE, **kwargs).stdout


def parse_entries(output, *, index=False):
    for row in output.split(b"\0"):
        if not row:
            continue
        details, path = row.split(b"\t", 1)
        mode, second, third = details.decode("ascii").split()
        if index and third != "0":
            raise ValueError("Repository guard cannot scan an unmerged index")
        yield Entry(path.decode("utf-8", errors="surrogateescape"), mode, second if index else third)


def outgoing_commits(root, remote, rows):
    tips, known = set(), set()
    for row in rows:
        _, tip, _, previous = row.split()
        if not OID.fullmatch(tip) or not OID.fullmatch(previous):
            raise ValueError("Invalid pre-push object ID")
        if tip.strip("0"):
            tips.add(tip)
        if previous.strip("0"):
            known.add(previous)
    if not tips:
        return []
    # Query the server rather than trusting possibly stale remote-tracking refs.
    for row in git("-C", root, "ls-remote", "--", remote).decode("ascii", errors="surrogateescape").splitlines():
        oid = row.split("\t", 1)[0]
        if not OID.fullmatch(oid):
            raise ValueError("Invalid remote object ID")
        known.add(oid)
    for tip in tips:
        git("-C", root, "rev-parse", "--verify", f"{tip}^{{commit}}")
    references = sorted(tips) + [f"^{oid}" for oid in sorted(known)]
    # Unknown remote objects are ignored, which conservatively scans more history.
    return git("-C", root, "rev-list", "--ignore-missing", "--stdin",
               input=("\n".join(references) + "\n").encode()).decode().splitlines()


def entries(root, mode, remote=None, rows=()):
    if mode == "staged":
        paths = set(git("-C", root, "diff", "--cached", "--no-renames", "--diff-filter=ACMTUXB",
                        "--name-only", "-z").split(b"\0"))
        for item in parse_entries(git("-C", root, "ls-files", "--stage", "-z"), index=True):
            if item.path.encode("utf-8", errors="surrogateescape") in paths:
                yield item
    elif mode == "tracked":
        yield from parse_entries(git("-C", root, "ls-files", "--stage", "-z"), index=True)
    else:
        for commit in outgoing_commits(root, remote or "origin", rows):
            yield from parse_entries(git("-C", root, "ls-tree", "-r", "-z", commit))


def has_drive_binding(data):
    if DRIVE_URL.search(data) or DOCS_URL.search(data):
        return True
    for match in DRIVE.finditer(data):
        value = next(value.strip() for value in match.groups() if value is not None)
        if value and not PLACEHOLDER.fullmatch(value):
            return True
    for match in DRIVE_MULTILINE.finditer(data):
        for line in match["value"].splitlines():
            scalar = line.strip()
            if scalar.startswith(b"#"):
                continue
            value = scalar.strip(b"""'" """).strip()
            if value and not PLACEHOLDER.fullmatch(value):
                return True
    return False


def has_env_binding(data):
    for pattern in ENV_BINDINGS:
        for match in pattern.finditer(data):
            value = next(value.strip() for value in match.groups() if value is not None)
            if value and not PLACEHOLDER.fullmatch(value):
                return True
    return False


def content_violations(path, data):
    if path not in SLACK_FIXTURES and SLACK_ID.search(data):
        yield "Slack ID"
    if has_drive_binding(data):
        yield "Drive folder binding"
    if has_env_binding(data):
        yield "private binding environment variable"
    if path != "LICENSE" and EMAIL.search(data):
        yield "email address"
    if TOKEN.search(data):
        yield "credential pattern"


def scan(mode, remote=None, rows=()):
    root = os.fsdecode(git("rev-parse", "--show-toplevel").removesuffix(b"\n"))
    violations, seen = set(), set()
    for entry in entries(root, mode, remote, rows):
        if entry in seen:
            continue
        seen.add(entry)
        parts = PurePosixPath(entry.path).parts
        name = parts[-1].lower()
        if FORBIDDEN_DIRS.intersection(part.lower() for part in parts[:-1]) or any(
            fnmatchcase(name, pattern) for pattern in FORBIDDEN_FILES
        ):
            violations.add((entry.path, "forbidden runtime path"))
        if entry.mode == "120000":
            violations.add((entry.path, "symlink"))
        elif entry.mode.startswith("100"):
            data = git("-C", root, "cat-file", "blob", entry.oid)
            violations.update((entry.path, reason) for reason in content_violations(entry.path, data))
    return sorted(violations)
