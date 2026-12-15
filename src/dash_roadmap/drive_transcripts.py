"""Fetch meeting transcripts from a private Google Drive folder into local team state."""

import hashlib
import json
import os
import re
from http.client import HTTPException, IncompleteRead
from pathlib import PurePosixPath
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener

from .local_config import DRIVE_FOLDER_SHAPE
from .pr_hygiene import RejectRedirects, timestamp
from .state_guard import UnsafeStatePathError, component

API = "https://www.googleapis.com/drive/v3"
TIMEOUT = 20
MAX_BYTES = 10 * 1024 * 1024
MAX_LIST_BYTES = 8 * 1024 * 1024
MAX_PAGES = 1000
CURSOR = "drive-cursor.json"
LOCK = "drive-transcripts.lock"
TRANSCRIPTS = "transcripts"
ENV_TOKEN = "DASH_ROADMAP_GOOGLE_ACCESS_TOKEN"
GOOGLE_DOC = "application/vnd.google-apps.document"
GOOGLE_APPS = "application/vnd.google-apps."
TEXT_TYPES = {"text/plain", "text/markdown", "text/x-markdown", "text/vtt", "application/x-subrip"}
EXTENSIONS = {".vtt", ".srt", ".txt", ".md"}
FILE_ID = re.compile(r"[A-Za-z0-9._-]+", re.ASCII)
SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)
# Cursor key that binds the watermark to one Drive folder.
FOLDER_KEY = "folder_id"
LIST_FIELDS = "nextPageToken,incompleteSearch,files(id,name,mimeType,modifiedTime,size)"


class DriveError(ValueError):
    """Google Drive data could not be read completely or safely."""


class TooLargeError(DriveError):
    """A Drive download exceeded the configured byte limit."""


class FolderMismatchError(DriveError):
    """The cursor was built for a different Drive folder than the configured one."""


def http_status(exc):
    """Only the numeric status of an HTTP error; reason phrases and bodies are remote text."""
    return exc.code if type(exc.code) is int else "unknown"


def env_token(environ=None):
    token = (os.environ if environ is None else environ).get(ENV_TOKEN)
    if not token:
        raise DriveError(f"Set {ENV_TOKEN} or configure a Google access token provider")
    if not re.fullmatch(r"[\x21-\x7e]+", token):
        raise DriveError("The Google access token has an invalid format")
    return token


def declared_length(headers):
    raw = headers.get("Content-Length")
    if raw is None:
        return None
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,19}", raw):
        raise DriveError("Drive response has an invalid Content-Length")
    return int(raw)


def http_get(url, headers, limit):
    """GET at most `limit` bytes; a body shorter or longer than its Content-Length is an error."""
    request = Request(url, headers=headers)
    try:
        with build_opener(RejectRedirects()).open(request, timeout=TIMEOUT) as response:
            if response.status != 200:
                raise DriveError(f"Unexpected Drive HTTP status: {response.status}")
            length = declared_length(response.headers)
            if length is not None and length > limit:
                raise TooLargeError(f"Drive response exceeds {limit} bytes")
            try:
                data = response.read(limit + 1)
            except IncompleteRead:
                raise DriveError("Drive download truncated before the end of the response") from None
            except HTTPException:
                raise DriveError("Drive response could not be read completely") from None
    except HTTPError as exc:
        raise DriveError(f"Drive HTTP error {http_status(exc)}") from None
    except (OSError, HTTPException):
        # Covers failures from both open() (e.g. BadStatusLine) and read(); remote text is dropped.
        raise DriveError("Drive request failed") from None
    if len(data) > limit:
        raise TooLargeError(f"Drive response exceeds {limit} bytes")
    if length is not None and len(data) != length:
        raise DriveError(f"Drive download truncated: received {len(data)} bytes but Content-Length is {length}")
    return data


def file_id(value):
    if not isinstance(value, str) or not FILE_ID.fullmatch(value):
        raise DriveError("Invalid Drive file ID")
    try:
        return component(value)
    except UnsafeStatePathError:
        raise DriveError("Invalid Drive file ID") from None


def drive_time(value):
    try:
        return timestamp(value)
    except ValueError:
        raise DriveError("Invalid Drive modifiedTime") from None


def listed_file(row):
    if not isinstance(row, dict):
        raise DriveError("Invalid Drive file entry")
    for key in ("name", "mimeType"):
        if not isinstance(row.get(key), str):
            raise DriveError(f"Invalid Drive file {key}")
    size = row.get("size")
    if size is not None and not (isinstance(size, str) and size.isdigit()):
        raise DriveError("Invalid Drive file size")
    drive_time(row.get("modifiedTime"))
    return {"id": file_id(row.get("id")), "name": row["name"], "mime_type": row["mimeType"],
            "modified_time": row["modifiedTime"], "size": None if size is None else int(size)}


class DriveClient:
    def __init__(self, token_provider=env_token, transport=http_get):
        self.token_provider = token_provider
        self.transport = transport

    def get(self, path, params, limit):
        headers = {"Authorization": f"Bearer {self.token_provider()}", "Accept": "*/*"}
        return self.transport(f"{API}/{path}?{urlencode(params)}", headers, limit)

    def list_folder(self, folder, since=None):
        """Return every non-trashed child of `folder`, sorted by (modifiedTime, id)."""
        if not isinstance(folder, str) or not DRIVE_FOLDER_SHAPE.fullmatch(folder):
            raise DriveError("Invalid Drive folder ID")
        query = f"'{folder}' in parents and trashed = false"
        if since is not None:
            drive_time(since)
            query += f" and modifiedTime >= '{since}'"
        params = {"q": query, "fields": LIST_FIELDS, "orderBy": "modifiedTime", "pageSize": 1000,
                  "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
        files, tokens = {}, set()
        for _ in range(MAX_PAGES):
            try:
                page = json.loads(self.get("files", params, MAX_LIST_BYTES))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise DriveError("Drive returned an invalid file listing") from exc
            if not isinstance(page, dict) or not isinstance(page.get("files"), list):
                raise DriveError("Drive returned an invalid file listing")
            if page.get("incompleteSearch"):
                raise DriveError("Drive reported an incomplete search; refusing a partial listing")
            for row in page["files"]:
                item = listed_file(row)
                if item["id"] in files:
                    raise DriveError("Drive listing changed during pagination; retry")
                files[item["id"]] = item
            token = page.get("nextPageToken")
            if token is None:
                # Drive cannot order by file ID, so the tie-break is applied after a complete read.
                return sorted(files.values(), key=lambda item: (drive_time(item["modified_time"]), item["id"]))
            if not isinstance(token, str) or not token or token in tokens:
                raise DriveError("Drive returned an invalid or repeated page token")
            tokens.add(token)
            params["pageToken"] = token
        raise DriveError(f"Drive listing exceeded {MAX_PAGES} pages")

    def download(self, item):
        path = f"files/{quote(file_id(item['id']), safe='')}"
        if item["mime_type"] == GOOGLE_DOC:
            return self.get(f"{path}/export", {"mimeType": "text/plain"}, MAX_BYTES)
        return self.get(path, {"alt": "media", "supportsAllDrives": "true"}, MAX_BYTES)


def supported(item):
    if item["mime_type"] == GOOGLE_DOC:
        return True
    if item["mime_type"].startswith(GOOGLE_APPS):
        return False
    return item["mime_type"] in TEXT_TYPES or PurePosixPath(item["name"].lower()).suffix in EXTENSIONS


def normalize(data):
    """Decode strict UTF-8, drop a byte-order mark, and use LF line endings."""
    text = data.decode("utf-8-sig")
    if "\x00" in text:
        raise UnicodeError("NUL byte in transcript text")
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def empty_cursor(team, folder):
    return {"schema_version": 1, "team": team, FOLDER_KEY: folder, "last_modified_time": None,
            "seen_ids_at_last_modified": [], "files": {}}


FOLDER_MISMATCH = (f"{CURSOR} belongs to a different Google Drive folder than the configured one; "
                   "run fetch-transcripts --reset-cursor to start over for the configured folder")


def validate_cursor(cursor, team):
    if (not isinstance(cursor, dict) or type(cursor.get("schema_version")) is not int
            or cursor["schema_version"] != 1 or cursor.get("team") != team):
        raise DriveError(f"{CURSOR}: expected schema version 1 for team {team}")
    if set(cursor) != set(empty_cursor(team, None)):
        raise DriveError(f"{CURSOR}: unexpected keys (run fetch-transcripts --reset-cursor to rebuild it)")
    if not isinstance(cursor[FOLDER_KEY], str) or not DRIVE_FOLDER_SHAPE.fullmatch(cursor[FOLDER_KEY]):
        raise DriveError(f"{CURSOR}: invalid Drive folder")
    if cursor["last_modified_time"] is not None:
        drive_time(cursor["last_modified_time"])
    seen = cursor["seen_ids_at_last_modified"]
    if not isinstance(seen, list) or (seen and cursor["last_modified_time"] is None):
        raise DriveError(f"{CURSOR}: invalid seen IDs")
    for value in seen:
        file_id(value)
    if not isinstance(cursor["files"], dict):
        raise DriveError(f"{CURSOR}: invalid files map")
    for key, entry in cursor["files"].items():
        file_id(key)
        if (not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str)
                or not SHA256.fullmatch(entry["sha256"])
                or entry.get("saved_file") != f"{TRANSCRIPTS}/{key}.txt"):
            raise DriveError(f"{CURSOR}: invalid file entry")
        drive_time(entry.get("modified_time"))
    return cursor


def read_cursor(state, team):
    """Return the validated cursor, or None when no transcripts have been fetched yet."""
    try:
        return validate_cursor(state.read_json(CURSOR), team)
    except FileNotFoundError:
        return None


def summary(item, **extra):
    return {"id": item["id"], "name": item["name"], "mime_type": item["mime_type"],
            "modified_time": item["modified_time"]} | extra


def fetch_transcripts(state, local, client, *, dry_run=False, reset_cursor=False):
    """Incrementally mirror supported Drive transcripts into `transcripts/<file_id>.txt`.

    The cursor is bound to one folder. `reset_cursor` discards it, so files fetched from a
    previous folder are no longer tracked and drift analysis ignores them. A real run holds the
    team's exclusive lock from reading the cursor to writing it, so concurrent runs cannot
    interleave transcripts and watermarks; a dry run writes nothing and takes no lock.
    """
    if dry_run:
        return mirror(state, local, client, dry_run=True, reset_cursor=reset_cursor)
    with state.lock(LOCK):
        return mirror(state, local, client, dry_run=False, reset_cursor=reset_cursor)


def mirror(state, local, client, *, dry_run, reset_cursor):
    team = local.team
    folder = local.require_drive_folder()
    cursor = None if reset_cursor else read_cursor(state, team)
    if cursor is None:
        cursor = empty_cursor(team, folder)
    elif cursor[FOLDER_KEY] != folder:
        raise FolderMismatchError(FOLDER_MISMATCH)
    since = cursor["last_modified_time"]
    watermark = drive_time(since) if since else None
    seen = set(cursor["seen_ids_at_last_modified"])
    listing = client.list_folder(folder, since)
    pending = [item for item in listing
               if watermark is None or drive_time(item["modified_time"]) > watermark
               or (drive_time(item["modified_time"]) == watermark and item["id"] not in seen)]
    report = {"team": team, "dry_run": dry_run, "listed": len(listing),
              "already_processed": len(listing) - len(pending),
              "fetched": [], "would_fetch": [], "skipped": []}

    def advance(item):
        nonlocal since, watermark
        stamp = drive_time(item["modified_time"])
        if watermark is None or stamp > watermark:
            since, watermark = item["modified_time"], stamp
            seen.clear()
        seen.add(item["id"])

    changed = reset_cursor and not dry_run
    try:
        for item in pending:
            if not supported(item):
                report["skipped"].append(summary(item, reason="unsupported file type"))
            elif item["size"] is not None and item["size"] > MAX_BYTES:
                report["skipped"].append(summary(item, reason=f"exceeds {MAX_BYTES} bytes"))
            elif dry_run:
                report["would_fetch"].append(summary(item))
            else:
                try:
                    text = normalize(client.download(item))
                except TooLargeError:
                    report["skipped"].append(summary(item, reason=f"exceeds {MAX_BYTES} bytes"))
                except UnicodeError:
                    report["skipped"].append(summary(item, reason="not UTF-8 text"))
                else:
                    saved = f"{TRANSCRIPTS}/{item['id']}.txt"
                    state.write_bytes(saved, text)
                    entry = {"name": item["name"], "mime_type": item["mime_type"],
                             "modified_time": item["modified_time"],
                             "sha256": hashlib.sha256(text).hexdigest(), "saved_file": saved,
                             "byte_size": len(text)}
                    cursor["files"][item["id"]] = entry
                    report["fetched"].append(summary(item, sha256=entry["sha256"], byte_size=len(text)))
            if not dry_run:
                advance(item)
                changed = True
    finally:
        if changed:
            cursor["last_modified_time"] = since
            cursor["seen_ids_at_last_modified"] = sorted(seen)
            state.write_json(CURSOR, cursor)
    report["last_modified_time"] = cursor["last_modified_time"]
    return report
