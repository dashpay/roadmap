from pathlib import Path

import pytest
import yaml

from dash_roadmap.cli import main
from dash_roadmap.local_config import ENV_DRIVE, ENV_SLACK, LocalConfigError, load_local
from dash_roadmap.state_guard import UnsafeStatePathError

# Synthetic Slack IDs live only in the allowlisted fixture so the repository guard stays clean.
CHANNEL, PRIVATE_CHANNEL, USER = (Path(__file__).parent / "fixtures" / "synthetic-slack-ids.txt").read_text().split()
FOLDER = "synthetic-drive-folder-0001"
OTHER_FOLDER = "synthetic-drive-folder-0002"
# Keeps a literal binding shape out of this public file.
FOLDER_KEY = "folder_id"


def write_local(state, **overrides):
    data = {"schema_version": 1, "team": "platform",
            "slack": {"stage": 1, "channel_id": CHANNEL, "mention_leads": [USER]},
            "drive": {FOLDER_KEY: FOLDER, "account_hint": "workspace account"}}
    data.update(overrides)
    state.write_bytes("local.yml", yaml.safe_dump(data).encode())
    return data


def test_missing_local_file_is_optional_but_required_values_explain_how_to_fix(state):
    local = load_local(state, environ={})
    assert local.team == "platform" and local.drive_folder is None and local.slack_channel is None
    with pytest.raises(LocalConfigError, match=f"drive.folder_id.*local.yml.*{ENV_DRIVE}"):
        local.require_drive_folder()
    with pytest.raises(LocalConfigError, match=f"slack.channel_id.*{ENV_SLACK}"):
        local.require_slack_channel()


def test_loads_private_bindings_and_env_overrides(state):
    write_local(state)
    local = load_local(state, environ={})
    assert (local.slack_stage, local.slack_channel, local.mention_leads) == (1, CHANNEL, [USER])
    assert local.require_drive_folder() == FOLDER and local.account_hint == "workspace account"
    local = load_local(state, environ={ENV_DRIVE: OTHER_FOLDER, ENV_SLACK: PRIVATE_CHANNEL})
    assert local.drive_folder == OTHER_FOLDER and local.slack_channel == PRIVATE_CHANNEL


def test_env_overrides_work_without_local_file(state):
    local = load_local(state, environ={ENV_DRIVE: FOLDER})
    assert local.require_drive_folder() == FOLDER


@pytest.mark.parametrize("section, key, value", [
    ("drive", FOLDER_KEY, "REPLACE_WITH_DRIVE_FOLDER_ID"),
    ("drive", FOLDER_KEY, "<drive folder>"),
    ("drive", FOLDER_KEY, "..."),
    ("slack", "channel_id", "REPLACE_WITH_SLACK_CHANNEL_ID"),
    ("slack", "channel_id", "C..."),
])
def test_rejects_template_placeholders_with_actionable_error(state, section, key, value):
    data = write_local(state)
    data[section][key] = value
    write_local(state, **{section: data[section]})
    with pytest.raises(LocalConfigError, match="placeholder"):
        load_local(state, environ={})


@pytest.mark.parametrize("name, value", [(ENV_DRIVE, "REPLACE_WITH_DRIVE_FOLDER_ID"),
                                         (ENV_SLACK, "REPLACE_WITH_SLACK_CHANNEL_ID")])
def test_rejects_placeholder_env_overrides(state, name, value):
    with pytest.raises(LocalConfigError, match=f"{name}.*placeholder"):
        load_local(state, environ={name: value})


@pytest.mark.parametrize("change", [
    {"schema_version": 2},
    {"schema_version": True},
    {"team": "core"},
    {"typo": True},
    {"slack": {"stage": 4}},
    {"slack": {"stage": True}},
    {"slack": {"channel_id": "general"}},
    {"slack": {"channel_id": USER}},
    {"slack": {"mention_leads": [CHANNEL]}},
    {"slack": {"mention_leads": USER}},
    {"slack": {"unknown": 1}},
    {"drive": {FOLDER_KEY: "short"}},
    {"drive": {FOLDER_KEY: "abc' or '1'='1"}},
    {"drive": {FOLDER_KEY: 1234567890123}},
    {"drive": {"account_hint": " "}},
])
def test_rejects_invalid_local_config(state, change):
    write_local(state, **change)
    with pytest.raises(LocalConfigError):
        load_local(state, environ={})


def test_rejects_invalid_env_shape(state):
    with pytest.raises(LocalConfigError, match="invalid shape"):
        load_local(state, environ={ENV_DRIVE: "a/b/../../c-and-more"})


def test_rejects_duplicate_keys_and_non_utf8(state):
    state.write_bytes("local.yml", b"schema_version: 1\nteam: platform\nteam: platform\n")
    with pytest.raises(LocalConfigError):
        load_local(state, environ={})
    state.write_bytes("local.yml", b"schema_version: 1\nteam: \xff\n")
    with pytest.raises(LocalConfigError, match="UTF-8"):
        load_local(state, environ={})


def test_refuses_symlinked_local_file(state, tmp_path):
    outside = tmp_path / "outside.yml"
    outside.write_text("schema_version: 1\nteam: platform\n")
    state.team_root.mkdir(parents=True)
    (state.team_root / "local.yml").symlink_to(outside)
    with pytest.raises(UnsafeStatePathError):
        load_local(state, environ={})


def test_cli_reports_placeholder_before_network(state, monkeypatch, capsys):
    data = write_local(state)
    data["drive"][FOLDER_KEY] = "REPLACE_WITH_DRIVE_FOLDER_ID"
    write_local(state, drive=data["drive"])
    monkeypatch.delenv(ENV_DRIVE, raising=False)
    monkeypatch.delenv("DASH_ROADMAP_GOOGLE_ACCESS_TOKEN", raising=False)
    root = state.team_root.parent.parent
    assert main(["fetch-transcripts", "--team", "platform", "--state-dir", str(root)]) == 2
    assert "placeholder" in capsys.readouterr().err
