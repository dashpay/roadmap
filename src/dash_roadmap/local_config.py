"""Load private per-team bindings that never live in the public repository."""

import os
import re
from dataclasses import dataclass, field

import yaml

from .config import ConfigError, UniqueLoader, object_keys, string

LOCAL_FILE = "local.yml"
MAX_BYTES = 64 * 1024
DRIVE_FOLDER_SHAPE = re.compile(r"[A-Za-z0-9_-]{10,128}", re.ASCII)
SLACK_CHANNEL_SHAPE = re.compile(r"[CGD][A-Z0-9]{8,20}", re.ASCII)
SLACK_USER_SHAPE = re.compile(r"[UW][A-Z0-9]{8,20}", re.ASCII)
# Template markers from the public setup guide; real IDs never contain these shapes.
PLACEHOLDER = re.compile(r"(?i)replace[_-]?with[_-].*|.*\.\.\..*|<.*>|\$\{.*\}|placeholder|changeme")
ENV_DRIVE = "DASH_ROADMAP_DRIVE_FOLDER_ID"
ENV_SLACK = "DASH_ROADMAP_SLACK_CHANNEL_ID"


class LocalConfigError(ConfigError):
    """The private local binding file or override is missing or invalid."""


@dataclass(frozen=True)
class LocalConfig:
    team: str
    slack_stage: int | None = None
    slack_channel: str | None = None
    mention_leads: list[str] = field(default_factory=list)
    drive_folder: str | None = None
    account_hint: str | None = None

    def require_drive_folder(self):
        if self.drive_folder is None:
            raise LocalConfigError(
                f"No Google Drive folder configured for team {self.team}: set drive.folder_id in "
                f"$DASH_ROADMAP_STATE_DIR/teams/{self.team}/{LOCAL_FILE} or export {ENV_DRIVE}"
            )
        return self.drive_folder

    def require_slack_channel(self):
        if self.slack_channel is None:
            raise LocalConfigError(
                f"No Slack channel configured for team {self.team}: set slack.channel_id in "
                f"$DASH_ROADMAP_STATE_DIR/teams/{self.team}/{LOCAL_FILE} or export {ENV_SLACK}"
            )
        return self.slack_channel


def checked_id(value, pattern, label, source):
    if not isinstance(value, str) or PLACEHOLDER.fullmatch(value):
        raise LocalConfigError(
            f"{label} in {source} is a placeholder or not a string; replace it with the real private ID"
        )
    if not pattern.fullmatch(value):
        raise LocalConfigError(f"{label} in {source} has an invalid shape")
    return value


def parse(text, team):
    try:
        data = yaml.load(text, Loader=UniqueLoader)
    except (yaml.YAMLError, ConfigError) as exc:
        raise LocalConfigError(f"{LOCAL_FILE}: invalid YAML ({exc})") from exc
    try:
        object_keys(data, "schema_version team", ("slack", "drive"))
    except ConfigError as exc:
        raise LocalConfigError(f"{LOCAL_FILE}: {exc}") from exc
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise LocalConfigError(f"{LOCAL_FILE}: expected schema_version 1")
    if data["team"] != team:
        raise LocalConfigError(f"{LOCAL_FILE}: team does not match {team}")
    values = {}
    slack = data.get("slack")
    if slack is not None:
        try:
            object_keys(slack, "", ("stage", "channel_id", "mention_leads"))
        except ConfigError as exc:
            raise LocalConfigError(f"{LOCAL_FILE} slack: {exc}") from exc
        if slack.get("stage") is not None:
            if type(slack["stage"]) is not int or slack["stage"] not in {1, 2, 3}:
                raise LocalConfigError(f"{LOCAL_FILE}: slack.stage must be 1, 2, or 3")
            values["slack_stage"] = slack["stage"]
        if slack.get("channel_id") is not None:
            values["slack_channel"] = checked_id(slack["channel_id"], SLACK_CHANNEL_SHAPE,
                                                    "slack.channel_id", LOCAL_FILE)
        leads = slack.get("mention_leads") or []
        if not isinstance(leads, list):
            raise LocalConfigError(f"{LOCAL_FILE}: slack.mention_leads must be a list")
        values["mention_leads"] = [checked_id(lead, SLACK_USER_SHAPE, "slack.mention_leads", LOCAL_FILE)
                                   for lead in leads]
    drive = data.get("drive")
    if drive is not None:
        try:
            object_keys(drive, "", ("folder_id", "account_hint"))
        except ConfigError as exc:
            raise LocalConfigError(f"{LOCAL_FILE} drive: {exc}") from exc
        if drive.get("folder_id") is not None:
            values["drive_folder"] = checked_id(drive["folder_id"], DRIVE_FOLDER_SHAPE,
                                                   "drive.folder_id", LOCAL_FILE)
        if drive.get("account_hint") is not None:
            try:
                values["account_hint"] = string(drive["account_hint"])
            except ConfigError as exc:
                raise LocalConfigError(f"{LOCAL_FILE}: drive.account_hint must be a nonempty string") from exc
    return values


def load_local(state, *, environ=None):
    """Read `local.yml` through the state guard, then apply environment overrides."""
    environ = os.environ if environ is None else environ
    team = state.team_root.name
    try:
        raw = state.read_bytes(LOCAL_FILE, limit=MAX_BYTES)
    except FileNotFoundError:
        values = {}
    else:
        try:
            values = parse(raw.decode("utf-8"), team)
        except UnicodeDecodeError as exc:
            raise LocalConfigError(f"{LOCAL_FILE}: expected UTF-8 text") from exc
    if environ.get(ENV_DRIVE):
        values["drive_folder"] = checked_id(environ[ENV_DRIVE], DRIVE_FOLDER_SHAPE, "Drive folder ID", ENV_DRIVE)
    if environ.get(ENV_SLACK):
        values["slack_channel"] = checked_id(environ[ENV_SLACK], SLACK_CHANNEL_SHAPE, "Slack channel ID", ENV_SLACK)
    return LocalConfig(team, **values)
