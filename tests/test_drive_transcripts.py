import hashlib
import json
from urllib.error import URLError
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from dash_roadmap import drive_transcripts
from dash_roadmap.drive_transcripts import (
    CURSOR,
    GOOGLE_DOC,
    MAX_BYTES,
    DriveClient,
    DriveError,
    TooLargeError,
    env_token,
    fetch_transcripts,
    http_get,
)
from dash_roadmap.local_config import LocalConfig

FOLDER = "synthetic-drive-folder-0001"
TOKEN = "synthetic-access-token"
T1, T2, T3 = "2026-12-14T09:00:00.000Z", "2026-12-15T09:00:00.000Z", "2026-12-15T11:00:00.000Z"


def drive_file(identifier, modified, *, name=None, mime="text/plain", size=None):
    row = {"id": identifier, "name": name or f"{identifier}.txt", "mimeType": mime, "modifiedTime": modified}
    if size is not None:
        row["size"] = str(size)
    return row


class FakeDrive:
    """Drive v3 stand-in that honors the folder query, `modifiedTime >=`, and page tokens."""

    def __init__(self, files=(), contents=None, page_size=2):
        self.files, self.contents, self.page_size = list(files), dict(contents or {}), page_size
        self.calls, self.failures, self.pages = [], {}, None

    def __call__(self, url, headers, limit):
        parts = urlsplit(url)
        params = {key: values[0] for key, values in parse_qs(parts.query).items()}
        self.calls.append((parts.path, params, headers, limit))
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        if parts.path == "/drive/v3/files":
            return json.dumps(self.page(params)).encode()
        identifier = unquote(parts.path.removeprefix("/drive/v3/files/").removesuffix("/export"))
        if identifier in self.failures:
            raise self.failures[identifier]
        data = self.contents[identifier]
        if len(data) > limit:
            raise TooLargeError("too large")
        return data

    def page(self, params):
        if self.pages is not None:
            return self.pages[int(params.get("pageToken", "0"))]
        query = params["q"]
        assert query.startswith(f"'{FOLDER}' in parents and trashed = false")
        since = query.partition("modifiedTime >= '")[2].rstrip("'") or None
        # Drive orders by modifiedTime only; reverse IDs inside equal times to prove the local tie-break.
        rows = sorted((row for row in self.files if since is None or row["modifiedTime"] >= since),
                      key=lambda row: row["id"], reverse=True)
        rows.sort(key=lambda row: row["modifiedTime"])
        start = int(params.get("pageToken", "0"))
        page = {"files": rows[start:start + self.page_size]}
        if start + self.page_size < len(rows):
            page["nextPageToken"] = str(start + self.page_size)
        return page

    def listings(self):
        return [params for path, params, *_ in self.calls if path == "/drive/v3/files"]

    def downloads(self):
        return [path for path, *_ in self.calls if path != "/drive/v3/files"]


def run(state, drive, **options):
    client = DriveClient(token_provider=lambda: TOKEN, transport=drive)
    return fetch_transcripts(state, LocalConfig("platform", drive_folder=FOLDER), client, **options)


def test_paginates_completely_with_shared_drive_flags_and_never_reports_token(state):
    files = [drive_file(f"file-{index}", T1) for index in range(5)]
    drive = FakeDrive(files, {row["id"]: f"line {row['id']}\n".encode() for row in files})
    report = run(state, drive)
    listings = drive.listings()
    assert [params.get("pageToken") for params in listings] == [None, "2", "4"]
    for params in listings:
        assert params["supportsAllDrives"] == params["includeItemsFromAllDrives"] == "true"
        assert params["orderBy"] == "modifiedTime" and "trashed = false" in params["q"]
        assert "nextPageToken" in params["fields"] and "incompleteSearch" in params["fields"]
    assert [row["id"] for row in report["fetched"]] == [f"file-{index}" for index in range(5)]
    assert TOKEN not in json.dumps(report)
    cursor = state.read_json(CURSOR)
    assert TOKEN not in json.dumps(cursor)
    assert set(cursor["files"]) == {row["id"] for row in files}


@pytest.mark.parametrize("pages, message", [
    ([{"files": [], "incompleteSearch": True}], "incomplete search"),
    ([{"files": [], "nextPageToken": "1"}, {"files": [], "nextPageToken": "1"}], "repeated page token"),
    ([{"nextPageToken": "1"}], "invalid file listing"),
    ([{"files": [drive_file("a-file", T1)], "nextPageToken": "1"}, {"files": [drive_file("a-file", T1)]}],
     "changed during pagination"),
    ([{"files": [drive_file("a-file", "yesterday")]}], "modifiedTime"),
])
def test_aborts_on_incomplete_or_inconsistent_listing(state, pages, message):
    drive = FakeDrive()
    drive.pages = pages
    with pytest.raises(DriveError, match=message):
        run(state, drive)
    assert drive.downloads() == [] and not state.team_root.exists()


def test_incremental_cursor_breaks_ties_at_identical_modified_time(state):
    files = [drive_file("a-early", T1), drive_file("c-tie", T2), drive_file("b-tie", T2)]
    drive = FakeDrive(files, {row["id"]: row["id"].encode() for row in files})
    first = run(state, drive)
    assert [row["id"] for row in first["fetched"]] == ["a-early", "b-tie", "c-tie"]
    cursor = state.read_json(CURSOR)
    assert cursor["last_modified_time"] == T2 and cursor["seen_ids_at_last_modified"] == ["b-tie", "c-tie"]

    drive.files += [drive_file("a-tie-late", T2), drive_file("d-new", T3)]
    drive.contents |= {"a-tie-late": b"late", "d-new": b"new"}
    drive.calls.clear()
    second = run(state, drive)
    assert drive.listings()[0]["q"].endswith(f"and modifiedTime >= '{T2}'")
    assert second["already_processed"] == 2
    assert [row["id"] for row in second["fetched"]] == ["a-tie-late", "d-new"]
    cursor = state.read_json(CURSOR)
    assert cursor["last_modified_time"] == T3 and cursor["seen_ids_at_last_modified"] == ["d-new"]
    assert set(cursor["files"]) == {"a-early", "b-tie", "c-tie", "a-tie-late", "d-new"}

    drive.calls.clear()
    assert run(state, drive)["fetched"] == [] and drive.downloads() == []


def test_google_docs_export_and_text_subtitle_downloads(state):
    files = [
        drive_file("doc-1", T1, name="Standup notes", mime=GOOGLE_DOC),
        drive_file("vtt-1", T1, name="standup.vtt", mime="text/vtt"),
        drive_file("srt-1", T1, name="standup.srt", mime="application/octet-stream"),
        drive_file("md-1", T1, name="notes.md", mime="text/markdown"),
        drive_file("pdf-1", T1, name="slides.pdf", mime="application/pdf"),
        drive_file("sheet-1", T1, name="plan.txt", mime="application/vnd.google-apps.spreadsheet"),
        drive_file("folder-1", T1, name="archive", mime="application/vnd.google-apps.folder"),
    ]
    contents = {
        "doc-1": "﻿Alice: we ship Friday\r\nBob: agreed\r".encode(),
        "vtt-1": b"WEBVTT\n\n00:00.000 --> 00:01.000\n<v Alice>Hello\n",
        "srt-1": b"1\n00:00:00,000 --> 00:00:01,000\nHello\n",
        "md-1": b"# Notes\n",
    }
    drive = FakeDrive(files, contents, page_size=10)
    report = run(state, drive)
    paths = {path.removeprefix("/drive/v3/files/"): params for path, params, *_ in drive.calls
             if path != "/drive/v3/files"}
    assert paths["doc-1/export"] == {"mimeType": "text/plain"}
    for identifier in ("vtt-1", "srt-1", "md-1"):
        assert paths[identifier] == {"alt": "media", "supportsAllDrives": "true"}
    assert {row["id"] for row in report["skipped"]} == {"pdf-1", "sheet-1", "folder-1"}
    saved = (state.team_root / "transcripts" / "doc-1.txt").read_bytes()
    assert saved == b"Alice: we ship Friday\nBob: agreed\n"
    cursor = state.read_json(CURSOR)
    entry = cursor["files"]["doc-1"]
    assert entry == {"name": "Standup notes", "mime_type": GOOGLE_DOC, "modified_time": T1,
                     "sha256": hashlib.sha256(saved).hexdigest(), "saved_file": "transcripts/doc-1.txt",
                     "byte_size": len(saved)}
    assert cursor["seen_ids_at_last_modified"] == sorted(row["id"] for row in files)


def test_enforces_ten_mebibyte_limit_and_utf8(state):
    files = [drive_file("big-meta", T1, size=MAX_BYTES + 1), drive_file("big-doc", T1, mime=GOOGLE_DOC),
             drive_file("binary", T1), drive_file("ok-file", T1)]
    contents = {"big-doc": b"x" * (MAX_BYTES + 1), "binary": b"\xff\xfe\x00", "ok-file": b"ok"}
    drive = FakeDrive(files, contents, page_size=10)
    report = run(state, drive)
    assert all(limit == MAX_BYTES for path, _, _, limit in drive.calls if path != "/drive/v3/files")
    assert "/drive/v3/files/big-meta" not in drive.downloads()
    reasons = {row["id"]: row["reason"] for row in report["skipped"]}
    assert reasons == {"big-meta": f"exceeds {MAX_BYTES} bytes", "big-doc": f"exceeds {MAX_BYTES} bytes",
                       "binary": "not UTF-8 text"}
    assert sorted(path.name for path in (state.team_root / "transcripts").iterdir()) == ["ok-file.txt"]


def test_http_get_reads_at_most_limit_plus_one_with_timeout(monkeypatch):
    seen = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size):
            seen["read"] = size
            return b"x" * size

    class Opener:
        def open(self, request, timeout):
            seen["timeout"] = timeout
            seen["authorization"] = request.get_header("Authorization")
            return Response()

    monkeypatch.setattr(drive_transcripts, "build_opener", lambda *handlers: Opener())
    with pytest.raises(TooLargeError):
        http_get("https://www.googleapis.com/drive/v3/files", {"Authorization": "Bearer x"}, 10)
    assert seen == {"read": 11, "timeout": 20, "authorization": "Bearer x"}


@pytest.mark.parametrize("identifier", ["../escape", "a/b", "..", ".git", "has space", "", "ä-file"])
def test_rejects_invalid_file_ids_before_any_download_or_write(state, identifier):
    drive = FakeDrive([drive_file("good-file", T1), drive_file(identifier, T1)], {"good-file": b"ok"})
    with pytest.raises(DriveError, match="Invalid Drive file ID"):
        run(state, drive)
    assert drive.downloads() == [] and not state.team_root.exists()


def test_dry_run_lists_without_downloading_or_moving_cursor(state):
    files = [drive_file("first", T1)]
    drive = FakeDrive(files, {"first": b"first"})
    run(state, drive)
    before = (state.team_root / CURSOR).read_bytes()
    drive.files.append(drive_file("second", T2))
    drive.calls.clear()
    report = run(state, drive, dry_run=True)
    assert [row["id"] for row in report["would_fetch"]] == ["second"] and report["fetched"] == []
    assert drive.downloads() == [] and drive.listings()
    assert (state.team_root / CURSOR).read_bytes() == before
    assert not (state.team_root / "transcripts" / "second.txt").exists()


def test_dry_run_on_fresh_state_writes_nothing(state):
    drive = FakeDrive([drive_file("first", T1)], {"first": b"first"})
    assert [row["id"] for row in run(state, drive, dry_run=True)["would_fetch"]] == ["first"]
    assert not state.team_root.exists()


def test_failed_download_keeps_progress_for_completed_files_only(state):
    files = [drive_file("one", T1), drive_file("two", T2), drive_file("three", T3)]
    drive = FakeDrive(files, {"one": b"1", "two": b"2", "three": b"3"})
    drive.failures["two"] = URLError("network down")
    with pytest.raises(URLError):
        run(state, drive)
    cursor = state.read_json(CURSOR)
    assert set(cursor["files"]) == {"one"} and cursor["last_modified_time"] == T1
    del drive.failures["two"]
    assert [row["id"] for row in run(state, drive)["fetched"]] == ["two", "three"]


def test_rejects_corrupt_cursor(state):
    state.write_json(CURSOR, {"schema_version": 1, "team": "core", "last_modified_time": None,
                              "seen_ids_at_last_modified": [], "files": {}})
    with pytest.raises(DriveError, match="team platform"):
        run(state, FakeDrive())
    state.write_json(CURSOR, {"schema_version": 1, "team": "platform", "last_modified_time": "x' or '1",
                              "seen_ids_at_last_modified": [], "files": {}})
    with pytest.raises(DriveError, match="modifiedTime"):
        run(state, FakeDrive())
    cursor = {"schema_version": 1, "team": "platform", "last_modified_time": None,
              "seen_ids_at_last_modified": [], "files": {"x-file": {
                  "sha256": "0" * 64, "saved_file": "transcripts/x-file.txt", "modified_time": None}}}
    state.write_json(CURSOR, cursor)
    with pytest.raises(DriveError, match="modifiedTime"):
        run(state, FakeDrive())
    cursor["files"]["x-file"]["saved_file"] = "../roadmap-state.json"
    state.write_json(CURSOR, cursor)
    with pytest.raises(DriveError, match="invalid entry"):
        run(state, FakeDrive())


def test_token_comes_from_environment_and_is_validated():
    assert env_token({"DASH_ROADMAP_GOOGLE_ACCESS_TOKEN": TOKEN}) == TOKEN
    with pytest.raises(DriveError, match="DASH_ROADMAP_GOOGLE_ACCESS_TOKEN"):
        env_token({})
    with pytest.raises(DriveError, match="invalid format"):
        env_token({"DASH_ROADMAP_GOOGLE_ACCESS_TOKEN": "bad\ntoken"})


def test_refuses_symlinked_transcripts_directory(state, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    state.team_root.mkdir(parents=True)
    (state.team_root / "transcripts").symlink_to(outside)
    with pytest.raises(ValueError):
        run(state, FakeDrive([drive_file("first", T1)], {"first": b"first"}))
    assert list(outside.iterdir()) == []
