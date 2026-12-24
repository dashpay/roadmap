
import os
import subprocess
from pathlib import Path
from time import perf_counter

import pytest

from dash_roadmap.repo_guard import content_violations, scan

SLACK_FIXTURE = "tests/fixtures/synthetic-slack-ids.txt"


def git(*args, signer=False):
    env = os.environ.copy()
    if signer:
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="commit.gpgsign", GIT_CONFIG_VALUE_0="false")
    return subprocess.check_output(["git", *args], text=True, env=env).strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    directory = tmp_path / "checkout"
    directory.mkdir()
    monkeypatch.chdir(directory)
    git("init", "-b", "master")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture" + "@" + "example.invalid")
    return directory


def commit(message, *paths):
    git("add", "--", *paths)
    git("commit", "-m", message, signer=True)
    return git("rev-parse", "HEAD")


def test_nonfalse_positive_and_explicit_synthetic_allowlist():
    fixtures = (Path(__file__).parent / "fixtures" / Path(SLACK_FIXTURE).name).read_bytes().split()
    assert list(content_violations("file.txt", b"OWNER MEMBER COLLABORATOR")) == []
    assert list(content_violations(SLACK_FIXTURE, b" ".join(fixtures))) == []
    assert len(fixtures) == 3
    for synthetic in fixtures:
        assert list(content_violations("tests/other.txt", synthetic)) == ["Slack ID"]
    for prefix, suffix in [(b"C02E", b"7CDBCTB"), (b"G1234", b"5678"), (b"U8S9", b"25N3E")]:
        assert list(content_violations("config.yml", prefix + suffix)) == ["Slack ID"]


def test_private_bindings_email_and_tokens():
    email = b"fixture" + b"@" + b"example.invalid"
    assert list(content_violations("LICENSE", email)) == []
    assert list(content_violations("file", email)) == ["email address"]
    assert list(content_violations("config.yml", b'drive_folder_id: "..."')) == []
    drive_binding = b'{"folder_' + b'id":"fixture-drive-id"}'
    assert list(content_violations("config.yml", drive_binding)) == ["Drive folder binding"]
    padded_binding = b"drive_folder_" + b"id: '  fixture-drive-id  '"
    assert list(content_violations("config.yml", padded_binding)) == ["Drive folder binding"]
    assert list(content_violations("file", b"ghp_" + b"a" * 30)) == ["credential pattern"]


def test_setup_template_placeholders_are_clean():
    key = b"drive:\n  folder_" + b"id: "
    for literal in (b"REPLACE_WITH_DRIVE_FOLDER_ID", b"REPLACE_WITH_SLACK_CHANNEL_ID",
                    b"REPLACE_WITH_SLACK_USER_ID", b"REPLACE_WITH_WORKSPACE_EMAIL"):
        assert list(content_violations("docs/DASHPM_SETUP.md", key + b'"' + literal + b'"\n')) == []
    for value in (b"REPLACE_WITH_SOMETHING", b"REPLACE_WITH_DRIVE_FOLDER_ID_1AbCdEfGh", b"REAL1AbCdEfGhIj"):
        assert list(content_violations("docs/DASHPM_SETUP.md", key + b'"' + value + b'"\n')) == [
            "Drive folder binding"]
    root = Path(__file__).resolve().parents[1]
    for path in ("README.md", "docs/DASHPM_SETUP.md", "skills/dashpm/SOUL.md", "skills/dashpm/roadmap-ops/SKILL.md"):
        assert list(content_violations(path, (root / path).read_bytes())) == []


DRIVE_ENV = b"DASH_ROADMAP_DRIVE_" + b"FOLDER_ID"
SLACK_ENV = b"DASH_ROADMAP_SLACK_" + b"CHANNEL_ID"


@pytest.mark.parametrize("line", [
    DRIVE_ENV + b"=1AbCdEfGhIjKlMn",
    b"export " + DRIVE_ENV + b"='private-folder-value'",
    b"set -gx " + DRIVE_ENV + b" private-folder-value",
    b"set -x " + SLACK_ENV + b' "private-channel"',
    b"  " + SLACK_ENV + b": private-channel",
    b'{"' + DRIVE_ENV + b'": "private-folder-value"}',
    SLACK_ENV + b"=REPLACE_WITH_SLACK_CHANNEL_ID_REAL",
])
def test_detects_private_binding_environment_assignments(line):
    assert "private binding environment variable" in list(content_violations("README.md", line))


@pytest.mark.parametrize("line", [
    DRIVE_ENV + b"=REPLACE_WITH_DRIVE_FOLDER_ID",
    SLACK_ENV + b'="REPLACE_WITH_SLACK_CHANNEL_ID"',
    DRIVE_ENV + b"=${DRIVE_FOLDER}",
    DRIVE_ENV + b"=$DRIVE_FOLDER",
    b"Set `" + DRIVE_ENV + b"` and `" + SLACK_ENV + b"` to override.",
    b'ENV_DRIVE = "' + DRIVE_ENV + b'"',
    b'monkeypatch.setenv("' + DRIVE_ENV + b'", FOLDER)',
    DRIVE_ENV + b"=",
])
def test_allows_documented_environment_placeholders(line):
    assert list(content_violations("README.md", line)) == []


@pytest.mark.parametrize("prefix, suffix", [(b"D02E", b"7CDBCTB"), (b"W1234", b"5678")])
def test_detects_direct_message_and_enterprise_slack_ids(prefix, suffix):
    assert list(content_violations("config.yml", prefix + suffix)) == ["Slack ID"]
    assert list(content_violations("config.yml", b"DASHPM WORKSPACE DOCUMENTATION")) == []


def test_email_scan_is_fast_on_long_ascii_runs():
    data = b"a" * 65_536
    start = perf_counter()
    assert list(content_violations("file.txt", data)) == []
    assert perf_counter() - start < 1


@pytest.mark.parametrize("prefix", [b"", b"u/0/"])
def test_private_drive_folder_links(prefix):
    url = b"https://drive.google.com/drive/" + prefix + b"folders/" + b"fixture_drive_folder"
    assert list(content_violations("README.md", url)) == ["Drive folder binding"]


@pytest.mark.parametrize("path", [b"open?id=", b"file/d/"])
def test_private_drive_file_links(path):
    link = b"https://drive.google.com/" + path + b"fixture_drive_file"
    assert list(content_violations("README.md", link)) == ["Drive folder binding"]


@pytest.mark.parametrize("key", [b"folder_id", b"drive_folder_id"])
@pytest.mark.parametrize("style", [b"", b" |", b" >-", b" |2- # comment"])
def test_multiline_drive_bindings(key, style):
    field = b"drive:\r\n  " + key + b":" + style + b"\r\n"
    assert list(content_violations("config.yml", field + b"    fixture_drive_folder\r\n")) == [
        "Drive folder binding",
    ]
    assert list(content_violations("config.yml", field + b"    ...\r\n")) == []
    assert list(content_violations("config.yml", field + b"  unrelated: value\r\n")) == []


@pytest.mark.parametrize("gap", [b" ", b"   "])
def test_drive_id_in_yaml_sequence_item(gap):
    field = b"drive:\n  -" + gap + b"folder_id:\n"
    key_indent = b" " * (3 + len(gap))
    assert list(content_violations("config.yml", field + key_indent + b"  fixture_drive_folder\n")) == [
        "Drive folder binding",
    ]
    assert list(content_violations("config.yml", field + key_indent + b"name: harmless\n")) == []


@pytest.mark.parametrize("name", ["x/a.sqlite3", "x/.env.production", "state/path", "x/history/a",
                                  "x/delivery/2026-12-21.json",
                                  "backups/plan.json", "transcripts/a", "summaries/a", "x/local.yml",
                                  "a.local.yml", "roadmap-state.json", "drive-cursor.json", "drift-report.json",
                                  "a.vtt", "a.srt", "a.bak"])
def test_staged_and_tracked_forbidden_paths(repo, name):
    file = repo / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("contents")
    git("add", "--", name)
    assert scan("staged") == [(name, "forbidden runtime path")]
    assert scan("tracked") == [(name, "forbidden runtime path")]


def test_staged_scans_index_even_when_worktree_is_clean(repo):
    path = repo / "file"
    path.write_text("fixture" + "@" + "example.invalid")
    git("add", "--", path.name)
    path.write_text("clean")
    assert scan("staged") == [(path.name, "email address")]


def test_git_mode_120000_fails_even_when_worktree_is_regular(repo):
    path = repo / "link"
    path.symlink_to("outside")
    git("add", "--", path.name)
    path.unlink()
    path.write_text("clean")
    assert scan("staged") == [("link", "symlink")]
    assert scan("tracked") == [("link", "symlink")]


def test_pre_push_sees_leaks_in_intermediate_outgoing_commits(repo):
    remote = repo.parent / "remote.git"
    git("init", "--bare", str(remote))
    path = repo / "safe.txt"
    path.write_text("clean")
    base = commit("Safe baseline", path.name)
    git("push", str(remote), "master")
    path.write_text("fixture" + "@" + "example.invalid")
    commit("Leak that survives in history", path.name)
    path.write_text("clean again")
    tip = commit("Remove leak from current tree", path.name)
    refs = [f"refs/heads/master {tip} refs/heads/master {base}\n"]
    assert scan("pre-push", str(remote), refs) == [(path.name, "email address")]
    path.unlink()
    path.symlink_to("outside")
    link_tip = commit("Symlink in outgoing commit", path.name)
    refs = [f"refs/heads/master {link_tip} refs/heads/feature {'0' * 40}\n"]
    assert scan("pre-push", str(remote), refs) == [(path.name, "email address"), (path.name, "symlink")]
    assert scan("pre-push", str(remote), [f"(delete) {'0' * 40} refs/heads/master {base}\n"]) == []


def test_all_scan_modes_use_the_git_root_from_subdirectories(repo, monkeypatch):
    remote = repo.parent / "remote.git"
    git("init", "--bare", str(remote))
    (repo / "nested").mkdir()
    (repo / "nested" / "safe.txt").write_text("safe")
    base = commit("Safe baseline", "nested/safe.txt")
    git("push", "../remote.git", "master")
    (repo / "root.txt").write_text("fixture" + "@" + "example.invalid")
    tip = commit("Leak at the root", "root.txt")
    (repo / "root.txt").write_text("second" + "@" + "example.invalid")
    git("add", "--", "root.txt")
    refs = [f"refs/heads/master {tip} refs/heads/master {base}\n"]
    expected = [("root.txt", "email address")]
    monkeypatch.chdir(repo / "nested")
    assert scan("staged") == scan("tracked") == scan("pre-push", "../remote.git", refs) == expected


CALENDAR_ENV = b"DASH_ROADMAP_CALENDAR_" + b"ID"


def test_calendar_template_placeholders_are_clean():
    template = (b"calendar:\n  calendar_id: \"REPLACE_WITH_CALENDAR_ID\"\n"
                b"  title_patterns: [\"REPLACE_WITH_MEETING_TITLE\"]\n"
                b"  recurring_event_ids: [\"REPLACE_WITH_RECURRING_EVENT_ID\"]\n")
    assert list(content_violations("docs/DASHPM_SETUP.md", template)) == []
    for value in (b"REPLACE_WITH_CALENDAR_ID", b"primary", b"${CALENDAR}"):
        line = b"set -gx " + CALENDAR_ENV + b" " + value
        assert list(content_violations("docs/DASHPM_SETUP.md", line)) == []


@pytest.mark.parametrize("line", [
    CALENDAR_ENV + b"=c_0123456789abcdef",
    b"set -gx " + CALENDAR_ENV + b" team-calendar-private",
    b'{"' + CALENDAR_ENV + b'": "team-calendar-private"}',
    CALENDAR_ENV + b"=REPLACE_WITH_CALENDAR_ID_REAL",
])
def test_detects_calendar_id_environment_assignments(line):
    assert "private binding environment variable" in list(content_violations("README.md", line))


def test_group_calendar_ids_are_email_shaped_and_detected():
    calendar_id = b"c_0123456789abcdef" + b"@" + b"group.calendar.google.com"
    assert "email address" in list(content_violations("docs/DASHPM_SETUP.md", b"calendar_id: " + calendar_id))


@pytest.mark.parametrize("path", [b"d/", b"u/0/d/"])
def test_private_google_docs_links(path):
    link = b"https://docs.google" + b".com/document/" + path + b"fixture_transcript_doc/edit"
    assert list(content_violations("README.md", link)) == ["Drive folder binding"]
    assert list(content_violations("README.md", b"https://docs.google" + b".com/document/d/<fileId>")) == []


def test_this_repository_is_clean():
    root = Path(__file__).resolve().parents[1]
    tracked = git("-C", str(root), "ls-files", "-z").split("\0")
    for path in tracked:
        file = root / path
        if path and file.is_file() and not file.is_symlink():
            assert list(content_violations(path, file.read_bytes())) == [], path


@pytest.mark.parametrize("name", [
    "outbox/card-example.json", "nested/latest-card.json", "latest-evidence.md",
    "latest-slack-blocks.json", "digest.slack-blocks.json",
    "LATEST-PREVIEW.HTML", "operator.card.json", "operator.preview.html", "preview-decisions.json",
])
def test_card_thread_and_preview_artifacts_are_forbidden(repo, name):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("artifact")
    git("add", "--", name)
    assert [file for file, _ in scan("staged")] == [name]
