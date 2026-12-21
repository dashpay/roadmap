
import json
import os
import shutil
import stat
from pathlib import Path

import pytest
import yaml

from dash_roadmap.cli import main
from dash_roadmap.config import ConfigError, load_team
from dash_roadmap.state_guard import StateGuard, UnsafeStatePathError

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def team_files(tmp_path):
    destination = tmp_path / "teams" / "platform"
    shutil.copytree(ROOT / "teams" / "platform", destination)
    return tmp_path, destination


def change(file, func):
    data = yaml.safe_load(file.read_text())
    func(data)
    file.write_text(yaml.safe_dump(data))


@pytest.mark.parametrize("team", ["../platform", "platform/x", "Platform", ".", "", "x" * 33, "x\n"])
def test_invalid_team_rejected_before_path_access(team, tmp_path):
    with pytest.raises(ConfigError, match="Invalid team"):
        load_team(team, tmp_path)
    with pytest.raises(UnsafeStatePathError, match="Invalid team"):
        StateGuard(tmp_path, team)


@pytest.mark.parametrize("file, mutate", [
    ("config", lambda data: data.update(typo=True)),
    ("config", lambda data: data.update(schema_version=True)),
    ("config", lambda data: data["github"].update(project_number=True)),
    ("config", lambda data: data["github"].update(trusted_author_associations=["CONTRIBUTOR"])),
    ("config", lambda data: data["github"]["repos"][0].update(tracked_branches="master")),
    ("config", lambda data: data["github"]["repos"][0].update(name="dashpay/..")),
    ("config", lambda data: data["github"]["repos"].append(data["github"]["repos"][0])),
    ("config", lambda data: data["pr_hygiene"].update(max_snapshot_age_hours=-1)),
    ("config", lambda data: data["pr_hygiene"].update(max_missing_prs_pct=float("nan"))),
    ("config", lambda data: data["pr_hygiene"].update(max_missing_prs_pct=101)),
    ("config", lambda data: data["pr_hygiene"].update(max_missing_prs_abs=True)),
    ("config", lambda data: data["decisions"].update(provider="personal")),
    ("config", lambda data: data["decisions"].update(enabled=1)),
    ("config", lambda data: data["decisions"].update(max_items_in_digest=21)),
    ("config", lambda data: data["decisions"].update(base_url="http://invalid.example")),
    ("releases", lambda data: data["releases"][0].update(branches="v5.2-dev")),
    ("config", lambda data: data["pr_hygiene"].update(base_url="http://invalid.example")),
    ("config", lambda data: data["pr_hygiene"].update(dashboard_url="https://invalid.example")),
    ("config", lambda data: data["status_mapping"].update(todo=["Done"])),
    ("config", lambda data: data["project_fields"].update(health=data["project_fields"]["status"])),
    ("releases", lambda data: data.update(active_release="10")),
    ("releases", lambda data: data.update(active_gates=["5.3 (PV17)"])),
    ("releases", lambda data: data["epics"].append(data["epics"][0])),
    ("releases", lambda data: data["epics"][0].update(gate="Other")),
    ("releases", lambda data: data["epics"][0].update(release="Other")),
    ("releases", lambda data: data["epics"][0].update(initial_status="Other")),
    ("releases", lambda data: data["releases"][0]["gates"][0].update(blocking="yes")),
    ("releases", lambda data: data["releases"][0].update(target_date="2027-02-30")),
    ("releases", lambda data: data["pr_overrides"].update({"#6807": "5.2/pq-dashpay"})),
    ("releases", lambda data: data["pr_overrides"].update({"DASHPAY/PLATFORM#6807": "5.2/pq-dashpay"})),
    ("releases", lambda data: data["pr_overrides"].update({"dashpay/platform#1": "5.2/unknown"})),
])
def test_rejects_invalid_config_and_releases(team_files, file, mutate):
    root, directory = team_files
    change(directory / f"{file}.yml", mutate)
    with pytest.raises(ConfigError):
        load_team("platform", root)


def test_duplicate_yaml_mapping_keys(team_files):
    root, directory = team_files
    file = directory / "config.yml"
    file.write_text(file.read_text() + "team: platform\n")
    with pytest.raises(ConfigError, match="duplicate YAML key"):
        load_team("platform", root)


def test_canonical_platform_and_another_team(team_files, platform):
    assert len(platform.releases) == 5 and len(platform.epics) == 21
    assert platform.active_gates == ["5.2 Testing (Dec 15)", "5.2 Release"]
    assert platform.pr_hygiene["max_snapshot_age_hours"] == 3
    assert platform.pr_overrides[("dashpay/platform", 6807)] == "5.2/pq-dashpay"
    root, directory = team_files
    other = directory.with_name("mobile")
    directory.rename(other)
    for file in other.iterdir():
        change(file, lambda data: data.update(team="mobile"))
    change(other / "releases.yml", lambda data: data["pr_overrides"].update(
        {"DASHPAY/TENDERDASH#6807": "5.2/pq-dashpay"}))
    assert load_team("mobile", root).pr_overrides[("dashpay/tenderdash", 6807)] == "5.2/pq-dashpay"


@pytest.mark.parametrize("target", ["../outside.json", "history/../outside.json", "./a.json", ".", "/x.json", "ä.json"])
def test_refuses_path_traversal(state, target):
    with pytest.raises(UnsafeStatePathError):
        state.write_json(target, {"ok": False})
    assert not state.team_root.exists()


@pytest.mark.parametrize("folder", ["", "history", "summaries", "backups", "transcripts", "history/inner"])
@pytest.mark.parametrize("is_file", [True, False])
def test_refuses_git_ancestors_and_target_parents(state, folder, is_file):
    nested = state.team_root / folder
    nested.mkdir(parents=True)
    marker = nested / ".git"
    if is_file:
        marker.write_text("gitdir: elsewhere")
    else:
        marker.mkdir()
    with pytest.raises(UnsafeStatePathError, match="Git repository"):
        state.write_json(nested / "payload.json", {})
    with pytest.raises(UnsafeStatePathError, match="Git repository"):
        state.read_json(nested / "payload.json")
    assert not (nested / "payload.json").exists()


def test_refuses_enclosing_git_tree_and_reports_exit_code(tmp_path):
    base = tmp_path.resolve()
    (base / ".git").mkdir()
    assert main(["sync", "--team", "platform", "--state-dir", str(base / "nested" / "data")]) == 2
    assert not (base / "nested").exists()


@pytest.mark.parametrize("relative_alias", [False, True])
def test_refuses_configured_git_work_tree_without_git_marker(tmp_path, monkeypatch, relative_alias):
    base = tmp_path.resolve()
    worktree = base / "worktree"
    worktree.mkdir()
    if relative_alias:
        (base / "alias").symlink_to(worktree, target_is_directory=True)
    monkeypatch.chdir(base)
    monkeypatch.setenv("GIT_WORK_TREE", "alias" if relative_alias else str(worktree))
    root = worktree / "runtime"
    with pytest.raises(UnsafeStatePathError, match="GIT_WORK_TREE"):
        StateGuard(root, "platform").write_json("data.json", {"safe": False})
    assert not root.exists()
    StateGuard(base / "outside", "platform").write_json("data.json", {"safe": True})


def test_refuses_bare_git_tree(tmp_path):
    for name in ("refs", "objects"):
        (tmp_path / name).mkdir()
    (tmp_path / "HEAD").touch()
    with pytest.raises(UnsafeStatePathError, match="Git repository"):
        StateGuard(tmp_path.resolve() / "runtime", "platform").validate()


@pytest.mark.parametrize("level", ["root", "team", "directory", "file", "lock"])
def test_refuses_symlinks_at_all_levels(state, tmp_path, level):
    other = tmp_path / "other"
    other.mkdir()
    sentinel = other / "item.json"
    sentinel.write_text("{}")
    targets = {
        "root": state.team_root.parent.parent, "team": state.team_root,
        "directory": state.team_root / "history", "file": state.team_root / "history" / "item.json",
        "lock": state.team_root / "bootstrap.lock",
    }
    target = targets[level]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(sentinel if level in {"file", "lock"} else other)
    if level == "lock":
        with pytest.raises(UnsafeStatePathError), state.bootstrap_lock():
            pytest.fail("Opened a symlink lock")
    else:
        with pytest.raises(UnsafeStatePathError):
            state.write_json("history/item.json", {"outside": True})
        with pytest.raises(UnsafeStatePathError):
            state.read_json("history/item.json")
    assert sentinel.read_text() == "{}"


def test_refuses_hardlinked_state(state, tmp_path):
    state.team_root.mkdir(parents=True)
    outside = tmp_path / "original.json"
    outside.write_text("{}")
    os.link(outside, state.team_root / "item.json")
    with pytest.raises(UnsafeStatePathError):
        state.write_json("item.json", {"outside": True})
    with pytest.raises(UnsafeStatePathError):
        state.read_json("item.json")
    assert outside.read_text() == "{}"


def test_atomic_replace_uses_same_verified_dir_fd(state, monkeypatch):
    original = os.replace
    original_open = os.open
    checked = []

    def create(path, flags, mode=0o777, *, dir_fd=None):
        if os.fspath(path).startswith(".roadmap-"):
            assert flags & (os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW) == os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            assert mode == 0o600 and dir_fd is not None
        return original_open(path, flags, mode, dir_fd=dir_fd)

    def replace(src, dst, *, src_dir_fd, dst_dir_fd):
        assert src_dir_fd == dst_dir_fd
        assert "/" not in src and dst == "item.json"
        with os.fdopen(original_open(src, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=src_dir_fd)) as data:
            assert json.load(data) == {"updated": True}
        checked.append(os.fstat(src_dir_fd).st_ino)
        original(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "open", create)
    monkeypatch.setattr(os, "replace", replace)
    state.write_json("history/item.json", {"updated": True})
    file = state.team_root / "history" / "item.json"
    assert checked == [file.parent.stat().st_ino]
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert state.read_json(file) == {"updated": True}


def test_atomic_replace_cleans_up_after_failure(state, monkeypatch):
    state.write_json("history/item.json", {"old": True})

    def fail(*args, **kwargs):
        raise OSError("rename failed")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="rename failed"):
        state.write_json("history/item.json", {"new": True})
    assert state.read_json("history/item.json") == {"old": True}
    assert sorted(file.name for file in (state.team_root / "history").iterdir()) == ["item.json"]


def test_refuses_moved_parent_during_atomic_write(state, tmp_path, monkeypatch):
    state.write_json("history/item.json", {"old": True})
    original_fsync = os.fsync
    moved = tmp_path / "relocated"
    replacement = tmp_path / "replacement"
    replacement.mkdir()

    def move_before_replace(fd):
        original_fsync(fd)
        parent = state.team_root / "history"
        parent.rename(moved)
        parent.symlink_to(replacement)

    monkeypatch.setattr(os, "fsync", move_before_replace)
    with pytest.raises(UnsafeStatePathError, match="moved during access"):
        state.write_json("history/item.json", {"new": True})
    assert not list(replacement.iterdir())
    assert json.loads((moved / "item.json").read_text()) == {"old": True}
    assert sorted(file.name for file in moved.iterdir()) == ["item.json"]


def test_prune_history_preserves_backups_and_non_regular_entries(state, tmp_path):
    target = tmp_path / "sentinel"
    target.write_text("keep")
    state.write_json("backups/2025-01-01.json", {"keep": True})
    for day in (1, 2, 3):
        state.write_json(f"history/2025-01-0{day}.json", {})
    history = state.team_root / "history"
    (history / "2025-01-04.json").symlink_to(target)
    (history / "2025-01-05.json").hardlink_to(target)
    (history / "README").write_text("keep")
    state.prune_history(keep=1)
    assert state.list_dir("history") == ["2025-01-03.json", "2025-01-04.json", "2025-01-05.json", "README"]
    assert target.read_text() == "keep" and state.read_json("backups/2025-01-01.json") == {"keep": True}
