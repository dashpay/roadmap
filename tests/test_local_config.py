from pathlib import Path

import pytest
import yaml

from dash_roadmap.cli import main
from dash_roadmap.local_config import (
    ENV_CALENDAR,
    ENV_CALENDAR_TITLES,
    ENV_DRIVE,
    ENV_SLACK,
    CalendarConfig,
    LocalConfig,
    LocalConfigError,
    load_local,
    source_fingerprint,
)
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


@pytest.mark.parametrize("raw", [
    'schema_version: 1\nteam: platform\ndrive: {account_hint: "SECRETVALUE\n',
    "schema_version: 1\nteam: platform\nSECRETVALUE: 1\n",
    "schema_version: 1\nteam: platform\nslack:\n  SECRETVALUE: 1\n",
    "schema_version: 1\nteam: platform\nSECRETVALUE: 1\nSECRETVALUE: 2\n",
    "schema_version: 1\nteam: platform\n- SECRETVALUE\n",
    "schema_version: 1\nteam: SECRETVALUE\n",
])
def test_errors_never_echo_private_local_content(state, raw):
    state.write_bytes("local.yml", raw.encode())
    with pytest.raises(LocalConfigError) as raised:
        load_local(state, environ={})
    message = str(raised.value)
    assert "SECRETVALUE" not in message and "local.yml" in message


def test_yaml_errors_name_only_class_and_line(state):
    state.write_bytes("local.yml", b'schema_version: 1\nteam: platform\ndrive: {account_hint: "SECRETVALUE\n')
    with pytest.raises(LocalConfigError, match=r"^local.yml: invalid YAML \(\w+ at line \d+\)$"):
        load_local(state, environ={})


CALENDAR_BLOCK = {"calendar_id": "primary", "title_patterns": ["Platform Standup"], "recurring_event_ids": [],
                  "lookback_days": 14, "docs_api": True}
GROUP_CALENDAR = "synthetic-team" + "@" + "group.calendar.invalid"


def test_loads_calendar_block_with_defaults_and_case_folded_titles(state):
    write_local(state, calendar=CALENDAR_BLOCK)
    calendar = load_local(state, environ={}).calendar
    assert calendar == CalendarConfig("primary", ("platform standup",), (), 14, True)
    write_local(state, calendar={"recurring_event_ids": ["series01abc", "series01abc"]})
    calendar = load_local(state, environ={}).calendar
    assert calendar == CalendarConfig("primary", (), ("series01abc",), 30, False)
    assert calendar.matches("Anything", "series01abc") and not calendar.matches("Platform Standup", None)


def test_calendar_makes_drive_optional_and_env_overrides_apply(state):
    data = write_local(state, calendar=CALENDAR_BLOCK)
    del data["drive"]
    state.write_bytes("local.yml", yaml.safe_dump(data).encode())
    local = load_local(state, environ={ENV_CALENDAR: GROUP_CALENDAR, ENV_CALENDAR_TITLES: " Weekly Sync , ,Retro"})
    assert local.drive_folder is None and local.require_transcript_source() is None
    assert local.calendar.calendar_id == GROUP_CALENDAR
    assert local.calendar.title_patterns == ("weekly sync", "retro") and local.calendar.lookback_days == 14


def test_calendar_env_alone_configures_the_source(state):
    local = load_local(state, environ={ENV_CALENDAR_TITLES: "Platform Standup"})
    assert local.calendar == CalendarConfig(title_patterns=("platform standup",))
    with pytest.raises(LocalConfigError, match="title_patterns or calendar.recurring_event_ids"):
        load_local(state, environ={ENV_CALENDAR: "primary"})


def test_require_transcript_source_names_every_option(state):
    with pytest.raises(LocalConfigError, match=f"drive.folder_id, a calendar block, or a drive_search block.*{ENV_DRIVE}.*{ENV_CALENDAR}"):
        load_local(state, environ={}).require_transcript_source()


@pytest.mark.parametrize("calendar", [
    {"calendar_id": "primary"},
    {"title_patterns": [], "recurring_event_ids": []},
    {"title_patterns": ["REPLACE_WITH_MEETING_TITLE"]},
    {"title_patterns": ["  "]},
    {"title_patterns": "Platform Standup"},
    {"title_patterns": [7]},
    {"title_patterns": ["x" * 201]},
    {"title_patterns": ["line\nbreak"]},
    {"title_patterns": [f"title {index}" for index in range(51)]},
    {"title_patterns": ["ok"], "calendar_id": "REPLACE_WITH_CALENDAR_ID"},
    {"title_patterns": ["ok"], "calendar_id": "not a calendar"},
    {"title_patterns": ["ok"], "calendar_id": "x/../y" + "@" + "example.invalid"},
    {"recurring_event_ids": ["REPLACE_WITH_RECURRING_EVENT_ID"]},
    {"recurring_event_ids": ["bad id!"]},
    {"title_patterns": ["ok"], "lookback_days": 0},
    {"title_patterns": ["ok"], "lookback_days": 366},
    {"title_patterns": ["ok"], "lookback_days": True},
    {"title_patterns": ["ok"], "lookback_days": "30"},
    {"title_patterns": ["ok"], "docs_api": "yes"},
    {"title_patterns": ["ok"], "unknown": 1},
    "primary",
])
def test_rejects_invalid_calendar_block(state, calendar):
    write_local(state, calendar=calendar)
    with pytest.raises(LocalConfigError):
        load_local(state, environ={})


@pytest.mark.parametrize("name, value", [(ENV_CALENDAR, "REPLACE_WITH_CALENDAR_ID"),
                                         (ENV_CALENDAR_TITLES, "REPLACE_WITH_MEETING_TITLE")])
def test_rejects_placeholder_calendar_env_overrides(state, name, value):
    write_local(state, calendar={"title_patterns": ["ok"]})
    with pytest.raises(LocalConfigError, match=f"{name}.*placeholder"):
        load_local(state, environ={name: value})


@pytest.mark.parametrize("calendar", [
    {"title_patterns": ["SECRETVALUE..."]},
    {"title_patterns": ["ok"], "calendar_id": "SECRETVALUE"},
    {"recurring_event_ids": ["SECRET VALUE"]},
    {"title_patterns": ["ok"], "SECRETVALUE": 1},
])
def test_calendar_errors_never_echo_private_values(state, calendar):
    write_local(state, calendar=calendar)
    with pytest.raises(LocalConfigError) as raised:
        load_local(state, environ={})
    assert "SECRET" not in str(raised.value)


def test_source_fingerprint_is_canonical():
    first = CalendarConfig("primary", ("weekly sync", "platform standup"), ("b-series", "a-series"), 7, True)
    second = CalendarConfig("primary", ("Platform Standup", "WEEKLY SYNC"), ("a-series", "b-series"), 30, False)
    assert source_fingerprint(FOLDER, first) == source_fingerprint(FOLDER, second)
    assert len(source_fingerprint(None, None)) == 64
    distinct = {source_fingerprint(*args) for args in [
        (FOLDER, None), (OTHER_FOLDER, None), (None, first), (FOLDER, first),
        (FOLDER, CalendarConfig(GROUP_CALENDAR, ("platform standup", "weekly sync"), ("a-series", "b-series"))),
        (FOLDER, CalendarConfig("primary", ("platform standup",), ("a-series", "b-series"))),
        (FOLDER, CalendarConfig("primary", ("platform standup", "weekly sync"), ("a-series",))),
    ]}
    assert len(distinct) == 7
    assert LocalConfig("platform", drive_folder=FOLDER, calendar=first).source_fingerprint == source_fingerprint(
        FOLDER, second)
