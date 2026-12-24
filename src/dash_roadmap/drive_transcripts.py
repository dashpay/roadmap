"""Fetch meeting transcripts from a private Google Drive folder, Google Calendar attachments, and Drive search."""

import hashlib
import json
import os
import re
import subprocess
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPException, IncompleteRead
from pathlib import PurePosixPath
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener

from .local_config import CALENDAR_ID_SHAPE, DRIVE_FOLDER_SHAPE, source_fingerprint
from .pr_hygiene import RejectRedirects, timestamp
from .state_guard import UnsafeStatePathError, component, validate_file_id

API = "https://www.googleapis.com/drive/v3"
CALENDAR_API = "https://www.googleapis.com/calendar/v3"
DOCS_API = "https://docs.googleapis.com/v1"
TIMEOUT = 20
MAX_BYTES = 10 * 1024 * 1024
MAX_LIST_BYTES = 8 * 1024 * 1024
MAX_METADATA_BYTES = 1024 * 1024
MAX_PAGES = 1000
MAX_DOC_DEPTH = 32
# Docs API failures that mean "use the Drive export instead" (no Docs API access or scope).
DOCS_FALLBACK_STATUSES = {403, 404}
# Drive metadata failures that mean the account cannot see an attached document.
INACCESSIBLE_STATUSES = {403, 404}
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
# Cursor key that binds the cursor to the whole transcript-source configuration.
SOURCE_KEY = "source_fingerprint"
LIST_FIELDS = "nextPageToken,incompleteSearch,files(id,name,mimeType,modifiedTime,size)"
METADATA_FIELDS = "id,name,mimeType,modifiedTime,size"
EVENT_FIELDS = ("nextPageToken,items(id,status,summary,recurringEventId,start(date,dateTime),"
                "attachments(fileId,fileUrl,mimeType,title))")
CALENDAR_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
ENV_ORCA = "ORCA_CLI_COMMAND"
ORCA_TIMEOUT = 120
# `orca drive search` returns at most 50 files per page.
ORCA_SEARCH_LIMIT = 50
MAX_ORCA_SEARCH_PAGES = 100
MAX_ORCA_READ_PAGES = 2000
MAX_ORCA_OUTPUT_BYTES = 16 * 1024 * 1024
ORCA_PAGE_TOKEN = re.compile(r"[\x21-\x7e]{1,2048}", re.ASCII)
# Epoch milliseconds from 2000-01-01 to 2200-01-01; anything else is not a real Drive timestamp.
MIN_EPOCH_MS, MAX_EPOCH_MS = 946_684_800_000, 7_258_118_400_000
DOC_URL = re.compile(r"https://docs\.google\.com/document/(?:u/[0-9]+/)?d/([A-Za-z0-9_-]+)(?:[/?#].*)?", re.ASCII)


class DriveError(ValueError):
    """Google Drive data could not be read completely or safely."""


class TooLargeError(DriveError):
    """A Drive download exceeded the configured byte limit."""


class HTTPStatusError(DriveError):
    """A Google API answered with an HTTP error; only the numeric status is kept."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


class CalendarError(DriveError):
    """Google Calendar events could not be read completely or safely."""


class OrcaDriveError(DriveError):
    """The `orca drive` CLI failed or returned data that is not safe to use.

    Messages are fixed text: subprocess stderr, file names, and file IDs are never included.
    """


class SourceMismatchError(DriveError):
    """The cursor was built for a different transcript-source configuration than the configured one."""


class FolderMismatchError(SourceMismatchError):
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
        status = http_status(exc)
        raise HTTPStatusError(f"Drive HTTP error {status}", status) from None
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

    def metadata(self, identifier):
        """Drive metadata for one file, in the same shape as a folder listing entry."""
        identifier = file_id(identifier)
        raw = self.get(f"files/{quote(identifier, safe='')}",
                       {"fields": METADATA_FIELDS, "supportsAllDrives": "true"}, MAX_METADATA_BYTES)
        try:
            item = listed_file(json.loads(raw))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DriveError("Drive returned invalid file metadata") from exc
        if item["id"] != identifier:
            raise DriveError("Drive returned metadata for a different file")
        return item

    def docs_text(self, identifier):
        """Text of every tab of a Google Doc through the Docs API (`includeTabsContent=true`)."""
        headers = {"Authorization": f"Bearer {self.token_provider()}", "Accept": "application/json"}
        url = f"{DOCS_API}/documents/{quote(file_id(identifier), safe='')}?includeTabsContent=true"
        raw = self.transport(url, headers, MAX_BYTES)
        try:
            text = document_text(json.loads(raw))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DriveError("Docs API returned an invalid document") from exc
        data = text.encode("utf-8")
        if len(data) > MAX_BYTES:
            raise TooLargeError(f"Document text exceeds {MAX_BYTES} bytes")
        return data

    def download(self, item, *, docs_api=False):
        path = f"files/{quote(file_id(item['id']), safe='')}"
        if item["mime_type"] == GOOGLE_DOC:
            if docs_api:
                try:
                    return self.docs_text(item["id"])
                except HTTPStatusError as exc:
                    if exc.status not in DOCS_FALLBACK_STATUSES:
                        raise
                except TooLargeError:
                    # Docs API JSON is far larger than the plain text, so the export may still fit.
                    pass
            return self.get(f"{path}/export", {"mimeType": "text/plain"}, MAX_BYTES)
        return self.get(path, {"alt": "media", "supportsAllDrives": "true"}, MAX_BYTES)


def nested(value, kind, label):
    if value is None:
        return kind()
    if not isinstance(value, kind):
        raise DriveError(f"Docs API returned an invalid {label}")
    return value


def content_text(content, out, depth):
    """Append paragraph text from Docs API structural elements, descending into tables."""
    if depth > MAX_DOC_DEPTH:
        raise DriveError("Docs API document is nested too deeply")
    for element in nested(content, list, "body"):
        element = nested(element, dict, "structural element")
        if "paragraph" in element:
            paragraph = nested(element["paragraph"], dict, "paragraph")
            for run in nested(paragraph.get("elements"), list, "paragraph"):
                run = nested(run, dict, "paragraph element")
                if "textRun" in run:
                    value = nested(run["textRun"], dict, "text run").get("content")
                elif "person" in run:
                    # Smart-chip names only; e-mail addresses stay out of the transcript text.
                    value = nested(nested(run["person"], dict, "person").get("personProperties"), dict,
                                   "person").get("name")
                elif "richLink" in run:
                    value = nested(nested(run["richLink"], dict, "rich link").get("richLinkProperties"), dict,
                                   "rich link").get("title")
                else:
                    continue
                if value is not None and not isinstance(value, str):
                    raise DriveError("Docs API returned invalid text")
                out.append(value or "")
        elif "table" in element:
            table = nested(element["table"], dict, "table")
            for row in nested(table.get("tableRows"), list, "table"):
                for cell in nested(nested(row, dict, "table row").get("tableCells"), list, "table row"):
                    content_text(nested(cell, dict, "table cell").get("content"), out, depth + 1)
        elif "tableOfContents" in element:
            content_text(nested(element["tableOfContents"], dict, "table of contents").get("content"), out,
                         depth + 1)


def tab_text(tabs, out, depth):
    if depth > MAX_DOC_DEPTH:
        raise DriveError("Docs API document is nested too deeply")
    for tab in nested(tabs, list, "tab list"):
        tab = nested(tab, dict, "tab")
        # Titles normally live in tabProperties; some responses carry them on the tab itself.
        titles = (nested(tab.get("tabProperties"), dict, "tab").get("title"), tab.get("title"))
        if any(value is not None and not isinstance(value, str) for value in titles):
            raise DriveError("Docs API returned an invalid tab title")
        title = next((value for value in titles if value), None)
        heading = " ".join((title or "Untitled tab").split())
        out.append(f"\n# {heading}\n\n")
        body = nested(nested(tab.get("documentTab"), dict, "tab").get("body"), dict, "tab")
        content_text(body.get("content"), out, depth + 1)
        tab_text(tab.get("childTabs"), out, depth + 1)


def document_text(document):
    """Plain text of a Docs API document: every tab (and child tab) as a titled section.

    Gemini meeting notes keep the summary and the transcript in separate tabs, which the
    Drive plain-text export may not include.
    """
    document = nested(document, dict, "document")
    out = []
    if document.get("tabs"):
        tab_text(document["tabs"], out, 0)
    else:
        content_text(nested(document.get("body"), dict, "document").get("content"), out, 0)
    return "".join(out).lstrip("\n")


def calendar_time(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def attachment_file_id(attachment):
    """The Drive file ID of an attached Google Doc, or None for any other attachment."""
    if not isinstance(attachment, dict):
        raise CalendarError("Calendar returned an invalid attachment")
    if attachment.get("mimeType") != GOOGLE_DOC:
        return None
    identifier = attachment.get("fileId")
    if identifier is None:
        url = attachment.get("fileUrl")
        match = DOC_URL.fullmatch(url) if isinstance(url, str) else None
        if match is None:
            raise CalendarError("Calendar attachment has no valid Google Docs file ID")
        identifier = match[1]
    try:
        return file_id(identifier)
    except DriveError:
        raise CalendarError("Calendar attachment has no valid Google Docs file ID") from None


def starts_within(event, time_min, time_max):
    """Whether an event starts inside [time_min, time_max]; Calendar's timeMin bounds the end instead."""
    start = event.get("start")
    if not isinstance(start, dict):
        raise CalendarError("Calendar returned an invalid event start")
    if isinstance(start.get("dateTime"), str):
        try:
            moment = timestamp(start["dateTime"])[0]
        except ValueError:
            raise CalendarError("Calendar returned an invalid event start") from None
        return time_min <= moment <= time_max
    if isinstance(start.get("date"), str) and CALENDAR_DATE.fullmatch(start["date"]):
        try:
            day = date.fromisoformat(start["date"])
        except ValueError:
            raise CalendarError("Calendar returned an invalid event start") from None
        # All-day events carry no time zone, so they are compared by calendar date.
        return time_min.astimezone(UTC).date() <= day <= time_max.astimezone(UTC).date()
    raise CalendarError("Calendar returned an invalid event start")


def calendar_event(row):
    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
        raise CalendarError("Calendar returned an invalid event")
    for key in ("status", "summary", "recurringEventId"):
        if row.get(key) is not None and not isinstance(row[key], str):
            raise CalendarError("Calendar returned an invalid event")
    if not isinstance(row.get("attachments", []), list):
        raise CalendarError("Calendar returned an invalid event")
    return row


class GoogleCalendarClient:
    """Read-only Calendar v3 client that discovers Google Docs attached to matching events."""

    def __init__(self, token_provider=env_token, transport=http_get):
        self.token_provider = token_provider
        self.transport = transport

    def get(self, path, params, limit):
        headers = {"Authorization": f"Bearer {self.token_provider()}", "Accept": "application/json"}
        try:
            return self.transport(f"{CALENDAR_API}/{path}?{urlencode(params)}", headers, limit)
        except HTTPStatusError as exc:
            raise CalendarError(f"Calendar HTTP error {exc.status}") from None
        except DriveError:
            raise CalendarError("Calendar request failed") from None

    def list_events(self, calendar_id, time_min, time_max):
        """Every event instance starting in [time_min, time_max), read across all pages."""
        if not isinstance(calendar_id, str) or not CALENDAR_ID_SHAPE.fullmatch(calendar_id):
            raise CalendarError("Invalid Calendar ID")
        params = {"singleEvents": "true", "orderBy": "startTime", "timeMin": calendar_time(time_min),
                  "timeMax": calendar_time(time_max), "maxResults": 250, "fields": EVENT_FIELDS}
        path = f"calendars/{quote(calendar_id, safe='')}/events"
        events, seen, tokens = [], set(), set()
        for _ in range(MAX_PAGES):
            try:
                page = json.loads(self.get(path, params, MAX_LIST_BYTES))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise CalendarError("Calendar returned an invalid event listing") from None
            if not isinstance(page, dict) or not isinstance(page.get("items", []), list):
                raise CalendarError("Calendar returned an invalid event listing")
            for row in page.get("items", []):
                event = calendar_event(row)
                if event["id"] in seen:
                    raise CalendarError("Calendar listing changed during pagination; retry")
                seen.add(event["id"])
                events.append(event)
            token = page.get("nextPageToken")
            if token is None:
                return events
            if not isinstance(token, str) or not token or token in tokens:
                raise CalendarError("Calendar returned an invalid or repeated page token")
            tokens.add(token)
            params["pageToken"] = token
        raise CalendarError(f"Calendar listing exceeded {MAX_PAGES} pages")

    def attached_docs(self, calendar, now):
        """Return (matched event count, attached Google Docs) for the lookback window ending at `now`.

        Docs are deduplicated by file ID in event start order; each is `{"id", "title"}`.
        """
        time_min = now - timedelta(days=calendar.lookback_days)
        events = self.list_events(calendar.calendar_id, time_min, now)
        matched, docs = 0, {}
        for event in events:
            if event.get("status") == "cancelled" or not starts_within(event, time_min, now):
                continue
            if not calendar.matches(event.get("summary"), event.get("recurringEventId")):
                continue
            matched += 1
            for attachment in event.get("attachments", []):
                identifier = attachment_file_id(attachment)
                if identifier is not None and identifier not in docs:
                    title = attachment.get("title")
                    docs[identifier] = {"id": identifier, "title": title if isinstance(title, str) else ""}
        return matched, list(docs.values())


def orca_executable(environ=None):
    """The `orca` CLI path from `ORCA_CLI_COMMAND`, or `orca` on PATH; it is run without a shell."""
    value = (os.environ if environ is None else environ).get(ENV_ORCA) or "orca"
    if "\x00" in value or not value.strip():
        raise OrcaDriveError(f"{ENV_ORCA} is invalid")
    return value


def run_orca(args, *, timeout=ORCA_TIMEOUT):
    """Run the `orca` CLI with an exact argument list; stderr is discarded and never surfaced."""
    try:
        completed = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise OrcaDriveError("Orca drive command timed out") from None
    except OSError:
        raise OrcaDriveError("Orca drive command could not be started") from None
    return completed.returncode, completed.stdout


def epoch_ms_time(value):
    """An RFC 3339 UTC timestamp for Orca's `modifiedAt` epoch milliseconds."""
    if type(value) is not int or not MIN_EPOCH_MS <= value <= MAX_EPOCH_MS:
        raise OrcaDriveError("Orca returned an invalid modifiedAt")
    moment = datetime.fromtimestamp(value // 1000, UTC).replace(microsecond=(value % 1000) * 1000)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value % 1000:03d}Z"


def orca_argument(value, label):
    """A nonempty string that `orca` cannot read as an option; it has no `--` separator."""
    if not isinstance(value, str) or not value or value.startswith("-"):
        raise OrcaDriveError(f"Invalid Orca drive {label}")
    return value


def orca_file_id(value):
    try:
        return orca_argument(file_id(validate_file_id(value)), "file ID")
    except (UnsafeStatePathError, DriveError):
        raise OrcaDriveError("Orca returned an invalid Drive file ID") from None


class OrcaDriveClient:
    """Drive search and text reads through the local `orca drive` CLI, which owns the Google OAuth tokens."""

    def __init__(self, account=None, *, runner=run_orca, executable=None):
        self.account = account
        self.runner = runner
        self.executable = executable

    def command(self, *args):
        executable = self.executable or orca_executable()
        account = ["--account", orca_argument(self.account, "account")] if self.account is not None else []
        return [executable, "drive", *args, *account, "--json"]

    def call(self, *args):
        code, stdout = self.runner(self.command(*args))
        if len(stdout) > MAX_ORCA_OUTPUT_BYTES:
            raise OrcaDriveError(f"Orca drive output exceeds {MAX_ORCA_OUTPUT_BYTES} bytes")
        if code != 0:
            raise OrcaDriveError(f"Orca drive command failed with exit code {code if type(code) is int else '?'}")
        try:
            data = json.loads(stdout)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise OrcaDriveError("Orca drive returned invalid JSON") from None
        if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(data.get("result"), dict):
            raise OrcaDriveError("Orca drive reported an error")
        return data["result"]

    def search(self, config, now):
        """Matching files modified within the lookback window ending at `now`, sorted by (modifiedTime, id).

        Every result page is read; entries are shaped like Drive folder listing entries.
        """
        time_min = now - timedelta(days=config.lookback_days)
        query = orca_argument(config.query, "search query")
        args, files, tokens = ["search", query, "--limit", str(ORCA_SEARCH_LIMIT)], {}, set()
        for _ in range(MAX_ORCA_SEARCH_PAGES):
            result = self.call(*args)
            rows = result.get("files")
            if not isinstance(rows, list):
                raise OrcaDriveError("Orca drive returned an invalid file listing")
            for row in rows:
                item = self.listed(row)
                moment = drive_time(item["modified_time"])[0]
                if not time_min <= moment <= now or not config.matches(item["name"], item["mime_type"]):
                    continue
                if item["id"] in files and files[item["id"]] != item:
                    raise OrcaDriveError("Orca drive listing changed during pagination; retry")
                files[item["id"]] = item
            token = result.get("nextPageToken")
            if token is None:
                return sorted(files.values(), key=lambda item: (drive_time(item["modified_time"]), item["id"]))
            if (not isinstance(token, str) or not ORCA_PAGE_TOKEN.fullmatch(token) or token.startswith("-")
                    or token in tokens):
                raise OrcaDriveError("Orca drive returned an invalid or repeated page token")
            tokens.add(token)
            args = ["search", query, "--limit", str(ORCA_SEARCH_LIMIT), "--page", token]
        raise OrcaDriveError(f"Orca drive search exceeded {MAX_ORCA_SEARCH_PAGES} pages")

    @staticmethod
    def listed(row):
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not isinstance(
                row.get("mimeType"), str):
            raise OrcaDriveError("Orca drive returned an invalid file entry")
        return {"id": orca_file_id(row.get("id")), "name": row["name"], "mime_type": row["mimeType"],
                "modified_time": epoch_ms_time(row.get("modifiedAt")), "size": None}

    def read(self, identifier):
        """UTF-8 text of one file, following `nextOffset` pages up to `MAX_BYTES` in total."""
        identifier = orca_file_id(identifier)
        parts, total, offset, offsets = [], 0, None, set()
        for _ in range(MAX_ORCA_READ_PAGES):
            args = ["read", identifier] if offset is None else ["read", identifier, "--offset", str(offset)]
            result = self.call(*args)
            text = result.get("text")
            if not isinstance(text, str):
                raise OrcaDriveError("Orca drive returned invalid file text")
            try:
                data = text.encode("utf-8")
            except UnicodeEncodeError:
                raise OrcaDriveError("Orca drive returned invalid file text") from None
            total += len(data)
            if total > MAX_BYTES:
                raise TooLargeError(f"Orca drive text exceeds {MAX_BYTES} bytes")
            parts.append(data)
            following = result.get("nextOffset")
            if type(following) is not int:
                if following is not None:
                    raise OrcaDriveError("Orca drive returned an invalid nextOffset")
                return b"".join(parts)
            if following in offsets or following <= (offset or 0):
                raise OrcaDriveError("Orca drive returned a repeated or backward nextOffset")
            offsets.add(following)
            offset = following
        raise OrcaDriveError(f"Orca drive read exceeded {MAX_ORCA_READ_PAGES} pages")


STUB_REASON = "empty_gemini_stub"
STUB_SUMMARY = "a summary wasn't produced for this meeting"
STUB_DETAILS = "details weren't produced for this meeting"
TRANSCRIPT_HEADING = re.compile(r"^(?:#{1,6}[ \t]+)?\*{0,2}transcript\*{0,2}[ \t]*$", re.IGNORECASE)
STUB_HEADING = re.compile(
    r"(?:summary|next steps|details|no suggested next steps\.?|notes by gemini|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* \d{1,2},? \d{4}(?:.*)?)",
    re.IGNORECASE,
)
STUB_FOOTER = re.compile(
    r"(?:please review gemini.s notes|you should review gemini.s notes|"
    r"get tips(?: and learn)?|please provide feedback|give feedback|"
    r"learn (?:more|how)|take a short survey|troubleshoot|"
    r"give us feedback|help us improve|was this summary helpful)", re.IGNORECASE,
)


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



def is_empty_gemini_stub(text):
    """Detect an empty Meet notes export while preserving substantive transcript sections."""
    text = text.replace("\u2018", "'").replace("\u2019", "'")
    lowered = text.casefold()
    if STUB_SUMMARY not in lowered or STUB_DETAILS not in lowered:
        return False
    lines = [line for line in text.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if TRANSCRIPT_HEADING.fullmatch(line) and any(
            tail.strip() for tail in lines[index + 1:] if not STUB_FOOTER.match(tail.strip(" *_["))
        ):
            return False
    remaining = []
    for index, line in enumerate(lines):
        text_line = re.sub(r"^#{1,6}[ \t]+", "", line.strip()).strip("*_ ").casefold()
        if (not text_line or STUB_HEADING.fullmatch(text_line) or STUB_FOOTER.match(text_line.lstrip("["))
                or text_line.startswith(("invited ", "attachments ", STUB_SUMMARY, STUB_DETAILS))
                or TRANSCRIPT_HEADING.fullmatch(line)
                or (index == 0 and line.startswith("# "))):
            continue
        remaining.append(text_line)
    return len("\n".join(remaining)) < 200


def empty_cursor(team, folder, fingerprint=None):
    """A fresh cursor; without `fingerprint` it is bound to a Drive-folder-only configuration."""
    return {"schema_version": 1, "team": team, FOLDER_KEY: folder,
            SOURCE_KEY: fingerprint or source_fingerprint(folder, None), "last_modified_time": None,
            "seen_ids_at_last_modified": [], "files": {}, "ignored_stubs": {}}


FOLDER_MISMATCH = (f"{CURSOR} belongs to a different Google Drive folder than the configured one; "
                   "run fetch-transcripts --reset-cursor to start over for the configured folder")
SOURCE_MISMATCH = (f"{CURSOR} belongs to a different transcript source (Drive folder or calendar filters) than "
                   "the configured one; run fetch-transcripts --reset-cursor to start over for the configured "
                   "source")


def check_source(cursor, folder, fingerprint, folder_error=FolderMismatchError, source_error=SourceMismatchError):
    """Raise unless the cursor was built for this Drive folder and source fingerprint."""
    if cursor[FOLDER_KEY] != folder:
        raise folder_error(FOLDER_MISMATCH)
    if cursor[SOURCE_KEY] != fingerprint:
        raise source_error(SOURCE_MISMATCH)


def validate_cursor(cursor, team):
    """Validate a cursor; a legacy cursor without a fingerprint is bound to its Drive folder alone."""
    if (not isinstance(cursor, dict) or type(cursor.get("schema_version")) is not int
            or cursor["schema_version"] != 1 or cursor.get("team") != team):
        raise DriveError(f"{CURSOR}: expected schema version 1 for team {team}")
    keys = set(empty_cursor(team, None)) - {SOURCE_KEY, "ignored_stubs"}
    if not keys <= cursor.keys() <= keys | {SOURCE_KEY, "ignored_stubs"}:
        raise DriveError(f"{CURSOR}: unexpected keys (run fetch-transcripts --reset-cursor to rebuild it)")
    folder = cursor[FOLDER_KEY]
    legacy = SOURCE_KEY not in cursor
    if (folder is None and legacy) or (folder is not None and (
            not isinstance(folder, str) or not DRIVE_FOLDER_SHAPE.fullmatch(folder))):
        raise DriveError(f"{CURSOR}: invalid Drive folder")
    if legacy:
        cursor[SOURCE_KEY] = source_fingerprint(folder, None)
    elif not isinstance(cursor[SOURCE_KEY], str) or not SHA256.fullmatch(cursor[SOURCE_KEY]):
        raise DriveError(f"{CURSOR}: invalid source fingerprint")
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
    stubs = cursor.setdefault("ignored_stubs", {})
    if not isinstance(stubs, dict) or stubs.keys() & cursor["files"].keys():
        raise DriveError(f"{CURSOR}: invalid ignored stubs map")
    for key, entry in stubs.items():
        file_id(key)
        if (not isinstance(entry, dict) or entry.keys() != {"modified_time", "reason"}
                or entry["reason"] != STUB_REASON):
            raise DriveError(f"{CURSOR}: invalid ignored stub entry")
        drive_time(entry["modified_time"])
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


def fetch_transcripts(state, local, client, *, calendar_client=None, search_client=None, dry_run=False,
                      reset_cursor=False, now=None):
    """Incrementally mirror supported transcripts into `transcripts/<file_id>.txt`.

    Sources are the configured Drive folder (watermarked by `modifiedTime`), Google Docs
    attached to matching Calendar events, and files found by a `drive_search` provider (both
    re-fetched when their `modifiedTime` advances), in any combination; a file found by several
    sources is fetched once. The cursor is bound to the Drive folder and the source fingerprint. `reset_cursor` discards it, so files fetched for a previous source are
    no longer tracked and drift analysis ignores them. A real run holds the team's exclusive
    lock from reading the cursor to writing it, so concurrent runs cannot interleave
    transcripts and watermarks; a dry run writes nothing and takes no lock.
    """
    options = {"calendar_client": calendar_client, "search_client": search_client, "reset_cursor": reset_cursor,
               "now": now or datetime.now(UTC)}
    if dry_run:
        return mirror(state, local, client, dry_run=True, **options)
    with state.lock(LOCK):
        return mirror(state, local, client, dry_run=False, **options)


def calendar_items(local, client, calendar_client, listing, cursor, now, report):
    """Calendar-attached docs not already in the Drive listing, plus those that need fetching."""
    if local.calendar is None:
        return [], []
    if calendar_client is None:
        raise CalendarError("A Calendar client is required for the calendar source")
    events, docs = calendar_client.attached_docs(local.calendar, now)
    listed = {item["id"] for item in listing}
    docs = [doc for doc in docs if doc["id"] not in listed]
    report["calendar_events"], report["calendar_docs"] = events, len(docs)
    items, pending = [], []
    for doc in docs:
        try:
            item = client.metadata(doc["id"])
        except HTTPStatusError as exc:
            if exc.status not in INACCESSIBLE_STATUSES:
                raise
            report["skipped"].append({"id": doc["id"], "name": doc["title"], "mime_type": GOOGLE_DOC,
                                      "modified_time": None, "reason": "not accessible"})
            continue
        if item["mime_type"] != GOOGLE_DOC:
            # The attachment claimed to be a Google Doc; Drive's own metadata is authoritative.
            report["skipped"].append(summary(item, reason="not a Google Doc"))
            continue
        items.append(item)
        if needs_fetch(item, cursor):
            pending.append(item)
    return items, pending


def needs_fetch(item, cursor):
    """A cached transcript or stub is current until Drive reports a newer revision."""
    stamp = drive_time(item["modified_time"])
    identifier = item["id"]
    return all(identifier not in entries or stamp > drive_time(entries[identifier]["modified_time"])
               for entries in (cursor["files"], cursor["ignored_stubs"]))


def search_items(local, search_client, found, cursor, now, report):
    """Drive search matches not already found by another source, plus those that need fetching."""
    if local.drive_search is None:
        return [], []
    if search_client is None:
        raise OrcaDriveError("An Orca drive client is required for the drive_search source")
    items = [item for item in search_client.search(local.drive_search, now) if item["id"] not in found]
    report["search_files"] = len(items)
    return items, [item for item in items if needs_fetch(item, cursor)]


def mirror(state, local, client, *, calendar_client, search_client, dry_run, reset_cursor, now):
    team = local.team
    local.require_transcript_source()
    folder, fingerprint = local.drive_folder, local.source_fingerprint
    cursor = None if reset_cursor else read_cursor(state, team)
    if cursor is None:
        cursor = empty_cursor(team, folder, fingerprint)
    else:
        check_source(cursor, folder, fingerprint)
    since = cursor["last_modified_time"]
    watermark = drive_time(since) if since else None
    seen = set(cursor["seen_ids_at_last_modified"])
    listing = client.list_folder(folder, since) if folder is not None else []
    pending = [item for item in listing
               if watermark is None or drive_time(item["modified_time"]) > watermark
               or (drive_time(item["modified_time"]) == watermark and item["id"] not in seen)]
    report = {"team": team, "dry_run": dry_run, "fetched": [], "would_fetch": [], "skipped": []}
    attached, attached_pending = calendar_items(local, client, calendar_client, listing, cursor, now, report)
    found = {item["id"] for item in (*listing, *attached)}
    searched, searched_pending = search_items(local, search_client, found, cursor, now, report)
    listed = len(listing) + len(attached) + len(searched)
    report |= {"listed": listed,
               "already_processed": listed - len(pending) - len(attached_pending) - len(searched_pending)}
    docs_api = local.calendar is not None and local.calendar.docs_api

    def advance(item):
        nonlocal since, watermark
        stamp = drive_time(item["modified_time"])
        if watermark is None or stamp > watermark:
            since, watermark = item["modified_time"], stamp
            seen.clear()
        seen.add(item["id"])

    def process(item, attached=False, download=None):
        if not supported(item):
            report["skipped"].append(summary(item, reason="unsupported file type"))
        elif item["size"] is not None and item["size"] > MAX_BYTES:
            report["skipped"].append(summary(item, reason=f"exceeds {MAX_BYTES} bytes"))
        elif dry_run:
            report["would_fetch"].append(summary(item))
        else:
            try:
                raw = download(item["id"]) if download else client.download(item, docs_api=docs_api)
                text = normalize(raw)
            except HTTPStatusError as exc:
                # A Calendar-only attachment the account cannot export stays retryable and blocks nothing.
                if not attached or exc.status not in INACCESSIBLE_STATUSES:
                    raise
                report["skipped"].append(summary(item, reason="not accessible"))
            except TooLargeError:
                report["skipped"].append(summary(item, reason=f"exceeds {MAX_BYTES} bytes"))
            except UnicodeError:
                report["skipped"].append(summary(item, reason="not UTF-8 text"))
            else:
                identifier = item["id"]
                saved = f"{TRANSCRIPTS}/{identifier}.txt"
                is_stub = is_empty_gemini_stub(text.decode("utf-8"))
                try:
                    if is_stub:
                        if identifier in cursor["files"]:
                            try:
                                state.unlink(saved)
                            except FileNotFoundError:
                                pass
                    else:
                        state.write_bytes(saved, text)
                except UnsafeStatePathError:
                    # The underlying message names the file, which carries the Drive file ID.
                    raise UnsafeStatePathError("Refusing to write transcript to unsafe state path") from None
                except OSError:
                    raise OSError("Failed to write transcript file") from None
                if is_stub:
                    cursor["files"].pop(identifier, None)
                    cursor["ignored_stubs"][identifier] = {
                        "modified_time": item["modified_time"], "reason": STUB_REASON,
                    }
                    report["skipped"].append(summary(item, reason=STUB_REASON))
                    return True
                cursor["ignored_stubs"].pop(identifier, None)
                entry = {"name": item["name"], "mime_type": item["mime_type"],
                         "modified_time": item["modified_time"],
                         "sha256": hashlib.sha256(text).hexdigest(), "saved_file": saved,
                         "byte_size": len(text)}
                cursor["files"][item["id"]] = entry
                report["fetched"].append(summary(item, sha256=entry["sha256"], byte_size=len(text)))
                return True
        return False

    changed = reset_cursor and not dry_run
    try:
        for item in pending:
            process(item)
            if not dry_run:
                advance(item)
                changed = True
        for item in attached_pending:
            # Attached docs are tracked per file, so they never advance the Drive folder watermark.
            changed = process(item, attached=True) or changed
        for item in searched_pending:
            # Search results are tracked per file as well; a failed read aborts the run.
            changed = process(item, download=search_client.read) or changed
    finally:
        if changed:
            cursor["last_modified_time"] = since
            cursor["seen_ids_at_last_modified"] = sorted(seen)
            state.write_json(CURSOR, cursor)
    report["last_modified_time"] = cursor["last_modified_time"]
    return report
