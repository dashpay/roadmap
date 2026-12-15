
import os
import subprocess
from pathlib import Path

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


@pytest.mark.parametrize("prefix", [b"", b"u/0/"])
def test_private_drive_folder_links(prefix):
    url = b"https://drive.google.com/drive/" + prefix + b"folders/" + b"fixture_drive_folder"
    assert list(content_violations("README.md", url)) == ["Drive folder binding"]


@pytest.mark.parametrize("key", [b"folder_id", b"drive_folder_id"])
@pytest.mark.parametrize("style", [b"", b" |", b" >-", b" |2- # comment"])
def test_multiline_drive_bindings(key, style):
    field = b"drive:\r\n  " + key + b":" + style + b"\r\n"
    assert list(content_violations("config.yml", field + b"    fixture_drive_folder\r\n")) == [
        "Drive folder binding",
    ]
    assert list(content_violations("config.yml", field + b"    ...\r\n")) == []
    assert list(content_violations("config.yml", field + b"  unrelated: value\r\n")) == []


@pytest.mark.parametrize("name", ["x/a.sqlite3", "x/.env.production", "state/path", "x/history/a",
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
