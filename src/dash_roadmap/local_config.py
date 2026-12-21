"""Load private per-team bindings that never live in the public repository."""

import hashlib
import json
import os
import re
from dataclasses import dataclass, field

import yaml

from .config import ConfigError, UniqueLoader, string

LOCAL_FILE = "local.yml"
MAX_BYTES = 64 * 1024
DRIVE_FOLDER_SHAPE = re.compile(r"[A-Za-z0-9_-]{10,128}", re.ASCII)
SLACK_CHANNEL_SHAPE = re.compile(r"[CGD][A-Z0-9]{8,20}", re.ASCII)
SLACK_ORCA_SHAPE = re.compile(r"slack:T[A-Z0-9]{8,20}:[CGD][A-Z0-9]{8,20}", re.ASCII)
SLACK_USER_SHAPE = re.compile(r"[UW][A-Z0-9]{8,20}", re.ASCII)
# Template markers from the public setup guide; real IDs never contain these shapes.
PLACEHOLDER = re.compile(r"(?i)replace[_-]?with[_-].*|.*\.\.\..*|<.*>|\$\{.*\}|placeholder|changeme")
# "primary" or an address-shaped calendar ID (user calendars and group calendars).
CALENDAR_ID_SHAPE = re.compile(r"primary|[A-Za-z0-9._%+-]{1,128}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}",
                               re.ASCII)
RECURRING_EVENT_SHAPE = re.compile(r"[A-Za-z0-9_]{5,1024}", re.ASCII)
MAX_TITLE_PATTERN = 200
MAX_SEARCH_TEXT = 200
MAX_SEARCH_MIME_TYPES = 20
DRIVE_SEARCH_PROVIDERS = ("orca",)
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
MIME_TYPE_SHAPE = re.compile(r"[a-z0-9][a-z0-9.+-]{0,63}/[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}", re.ASCII)
ACCOUNT_SHAPE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}", re.ASCII)
MAX_CALENDAR_FILTERS = 50
DEFAULT_LOOKBACK_DAYS = 30
MAX_LOOKBACK_DAYS = 365
ENV_DRIVE = "DASH_ROADMAP_DRIVE_FOLDER_ID"
ENV_SLACK = "DASH_ROADMAP_SLACK_CHANNEL_ID"
ENV_SLACK_ORCA = "DASH_ROADMAP_SLACK_ORCA_TARGET"
ENV_CALENDAR = "DASH_ROADMAP_CALENDAR_ID"
ENV_CALENDAR_TITLES = "DASH_ROADMAP_CALENDAR_TITLES"
# Keys of the canonical transcript-source description that `source_fingerprint` hashes.
FINGERPRINT_FOLDER = "drive_folder_id"
FINGERPRINT_CALENDAR = "calendar_id"
FINGERPRINT_TITLES = "title_patterns"
FINGERPRINT_EVENTS = "recurring_event_ids"
# Present only when a `drive_search` source is configured, so older fingerprints stay unchanged.
FINGERPRINT_SEARCH = "drive_search"


class LocalConfigError(ConfigError):
    """The private local binding file or override is missing or invalid."""


@dataclass(frozen=True)
class CalendarConfig:
    """Google Calendar events whose attached Google Docs are meeting transcripts.

    An event matches when its `recurringEventId` is listed or its summary contains any
    title pattern (case-insensitive). Title patterns are stored case-folded.
    """

    calendar_id: str = "primary"
    title_patterns: tuple[str, ...] = ()
    recurring_event_ids: tuple[str, ...] = ()
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    docs_api: bool = False

    def matches(self, summary, recurring_event_id):
        if recurring_event_id is not None and recurring_event_id in self.recurring_event_ids:
            return True
        folded = summary.casefold() if isinstance(summary, str) else ""
        return any(pattern.casefold() in folded for pattern in self.title_patterns)


@dataclass(frozen=True)
class DriveSearchConfig:
    """Drive files found by a search through a local provider (currently the `orca` CLI).

    A file matches when its MIME type is listed, its name starts with `name_prefix`
    (case-insensitive, when set), and it was modified within the last `lookback_days`.
    """

    query: str
    provider: str = "orca"
    name_prefix: str | None = None
    mime_types: tuple[str, ...] = (GOOGLE_DOC_MIME,)
    account: str | None = None
    lookback_days: int = DEFAULT_LOOKBACK_DAYS

    def matches(self, name, mime_type):
        if mime_type not in self.mime_types:
            return False
        return self.name_prefix is None or name.casefold().startswith(self.name_prefix.casefold())

    def canonical(self):
        return {
            "provider": self.provider,
            "query": self.query.casefold(),
            "name_prefix": self.name_prefix.casefold() if self.name_prefix is not None else None,
            "mime_types": sorted(set(self.mime_types)),
            "account": self.account.casefold() if self.account is not None else None,
        }


def source_fingerprint(drive_folder, calendar, drive_search=None):
    """SHA-256 of the canonical transcript-source configuration.

    Cursors and drift reports record it so transcripts and findings from one source
    configuration are never presented as evidence for another. `lookback_days` and
    `docs_api` only bound or shape reads, so they are not part of it.
    """
    canonical = {
        FINGERPRINT_FOLDER: drive_folder,
        FINGERPRINT_CALENDAR: calendar.calendar_id if calendar else None,
        FINGERPRINT_TITLES: sorted({pattern.casefold() for pattern in calendar.title_patterns}) if calendar else [],
        FINGERPRINT_EVENTS: sorted(set(calendar.recurring_event_ids)) if calendar else [],
    }
    if drive_search is not None:
        canonical[FINGERPRINT_SEARCH] = drive_search.canonical()
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class LocalConfig:
    team: str
    slack_stage: int | None = None
    slack_channel: str | None = None
    mention_leads: list[str] = field(default_factory=list)
    drive_folder: str | None = None
    account_hint: str | None = None
    calendar: CalendarConfig | None = None
    drive_search: DriveSearchConfig | None = None
    slack_orca_target: str | None = None

    @property
    def source_fingerprint(self):
        return source_fingerprint(self.drive_folder, self.calendar, self.drive_search)

    def require_transcript_source(self):
        if self.drive_folder is None and self.calendar is None and self.drive_search is None:
            raise LocalConfigError(
                f"No transcript source configured for team {self.team}: set drive.folder_id, a calendar "
                f"block, or a drive_search block in $DASH_ROADMAP_STATE_DIR/teams/{self.team}/{LOCAL_FILE}, "
                f"or export {ENV_DRIVE} or {ENV_CALENDAR} with {ENV_CALENDAR_TITLES}"
            )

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


def title_pattern(value, source):
    if not isinstance(value, str) or PLACEHOLDER.fullmatch(value.strip()):
        raise LocalConfigError(
            f"calendar title pattern in {source} is a placeholder or not a string; replace it with a meeting title"
        )
    pattern = value.strip()
    if not pattern or len(pattern) > MAX_TITLE_PATTERN or not pattern.isprintable():
        raise LocalConfigError(f"calendar title pattern in {source} must be 1 to {MAX_TITLE_PATTERN} "
                               "printable characters")
    return pattern.casefold()


def filters(values, label, source, check):
    if not isinstance(values, list):
        raise LocalConfigError(f"{label} in {source} must be a list")
    if len(values) > MAX_CALENDAR_FILTERS:
        raise LocalConfigError(f"{label} in {source} has more than {MAX_CALENDAR_FILTERS} entries")
    return tuple(dict.fromkeys(check(value) for value in values))


def parse_calendar(calendar):
    mapping(calendar, "calendar", (), ("calendar_id", "title_patterns", "recurring_event_ids", "lookback_days",
                                       "docs_api"))
    values = {}
    if calendar.get("calendar_id") is not None:
        values["calendar_id"] = checked_id(calendar["calendar_id"], CALENDAR_ID_SHAPE, "calendar.calendar_id",
                                           LOCAL_FILE)
    values["title_patterns"] = filters(calendar.get("title_patterns") or [], "calendar.title_patterns",
                                       LOCAL_FILE, lambda value: title_pattern(value, LOCAL_FILE))
    values["recurring_event_ids"] = filters(
        calendar.get("recurring_event_ids") or [], "calendar.recurring_event_ids", LOCAL_FILE,
        lambda value: checked_id(value, RECURRING_EVENT_SHAPE, "calendar.recurring_event_ids", LOCAL_FILE))
    if calendar.get("lookback_days") is not None:
        days = calendar["lookback_days"]
        if type(days) is not int or not 1 <= days <= MAX_LOOKBACK_DAYS:
            raise LocalConfigError(f"{LOCAL_FILE}: calendar.lookback_days must be an integer from 1 to "
                                   f"{MAX_LOOKBACK_DAYS}")
        values["lookback_days"] = days
    if calendar.get("docs_api") is not None:
        if type(calendar["docs_api"]) is not bool:
            raise LocalConfigError(f"{LOCAL_FILE}: calendar.docs_api must be true or false")
        values["docs_api"] = calendar["docs_api"]
    return values


def search_text(value, label):
    """A printable search term or name prefix; the message names the field, never the value."""
    if not isinstance(value, str) or PLACEHOLDER.fullmatch(value.strip()):
        raise LocalConfigError(f"{label} in {LOCAL_FILE} is a placeholder or not a string; replace it with real text")
    text = value.strip()
    if not text or len(text) > MAX_SEARCH_TEXT or not text.isprintable():
        raise LocalConfigError(f"{label} in {LOCAL_FILE} must be 1 to {MAX_SEARCH_TEXT} printable characters")
    return text


def parse_drive_search(search):
    mapping(search, "drive_search", ("query",), ("provider", "name_prefix", "mime_types", "account",
                                                 "lookback_days"))
    values = {}
    provider = search.get("provider", "orca")
    if provider not in DRIVE_SEARCH_PROVIDERS:
        raise LocalConfigError(f"{LOCAL_FILE}: drive_search.provider must be one of {list(DRIVE_SEARCH_PROVIDERS)}")
    values["provider"] = provider
    values["query"] = search_text(search["query"], "drive_search.query")
    if values["query"].startswith("-"):
        # The provider CLI has no `--` separator, so a leading dash would be read as an option.
        raise LocalConfigError(f"{LOCAL_FILE}: drive_search.query must not start with '-'")
    if search.get("name_prefix") is not None:
        values["name_prefix"] = search_text(search["name_prefix"], "drive_search.name_prefix")
    if search.get("mime_types") is not None:
        types = search["mime_types"]
        if not isinstance(types, list) or not types or len(types) > MAX_SEARCH_MIME_TYPES:
            raise LocalConfigError(f"{LOCAL_FILE}: drive_search.mime_types must be a list of 1 to "
                                   f"{MAX_SEARCH_MIME_TYPES} MIME types")
        if not all(isinstance(value, str) and MIME_TYPE_SHAPE.fullmatch(value) for value in types):
            raise LocalConfigError(f"{LOCAL_FILE}: drive_search.mime_types has an invalid MIME type")
        values["mime_types"] = tuple(dict.fromkeys(types))
    if search.get("account") is not None:
        values["account"] = checked_id(search["account"], ACCOUNT_SHAPE, "drive_search.account", LOCAL_FILE)
        if values["account"].startswith("-"):
            # Passed to the provider CLI as an argument, so it must not look like an option.
            raise LocalConfigError(f"{LOCAL_FILE}: drive_search.account must not start with '-'")
    if search.get("lookback_days") is not None:
        days = search["lookback_days"]
        if type(days) is not int or not 1 <= days <= MAX_LOOKBACK_DAYS:
            raise LocalConfigError(f"{LOCAL_FILE}: drive_search.lookback_days must be an integer from 1 to "
                                   f"{MAX_LOOKBACK_DAYS}")
        values["lookback_days"] = days
    return DriveSearchConfig(**values)


def yaml_error(exc):
    """Describe a parse failure by class and line only; YAML messages quote private file content."""
    if isinstance(exc, ConfigError):
        return f"{LOCAL_FILE}: invalid YAML (duplicate or non-string mapping key)"
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    where = f" at line {mark.line + 1}" if mark is not None else ""
    return f"{LOCAL_FILE}: invalid YAML ({type(exc).__name__}{where})"


def mapping(value, label, required, optional):
    """Check mapping keys, naming only expected keys so unexpected private text is never echoed."""
    if not isinstance(value, dict):
        raise LocalConfigError(f"{LOCAL_FILE}: {label} must be a mapping")
    missing = sorted(set(required) - value.keys())
    unexpected = len(value.keys() - set(required) - set(optional))
    if missing or unexpected:
        raise LocalConfigError(f"{LOCAL_FILE}: {label} is missing {missing} or has {unexpected} unexpected keys; "
                               f"allowed keys are {sorted({*required, *optional})}")
    return value


def parse(text, team):
    try:
        data = yaml.load(text, Loader=UniqueLoader)
    except (yaml.YAMLError, ConfigError) as exc:
        raise LocalConfigError(yaml_error(exc)) from None
    mapping(data, "the document", ("schema_version", "team"), ("slack", "drive", "calendar", "drive_search"))
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise LocalConfigError(f"{LOCAL_FILE}: expected schema_version 1")
    if data["team"] != team:
        raise LocalConfigError(f"{LOCAL_FILE}: team does not match {team}")
    values = {}
    slack = data.get("slack")
    if slack is not None:
        mapping(slack, "slack", (), ("stage", "channel_id", "mention_leads", "orca_target"))
        if slack.get("stage") is not None:
            if type(slack["stage"]) is not int or slack["stage"] not in {1, 2, 3}:
                raise LocalConfigError(f"{LOCAL_FILE}: slack.stage must be 1, 2, or 3")
            values["slack_stage"] = slack["stage"]
        if slack.get("channel_id") is not None:
            values["slack_channel"] = checked_id(slack["channel_id"], SLACK_CHANNEL_SHAPE,
                                                    "slack.channel_id", LOCAL_FILE)
        if slack.get("orca_target") is not None:
            values["slack_orca_target"] = checked_id(slack["orca_target"], SLACK_ORCA_SHAPE,
                                                     "slack.orca_target", LOCAL_FILE)
        leads = slack.get("mention_leads") or []
        if not isinstance(leads, list):
            raise LocalConfigError(f"{LOCAL_FILE}: slack.mention_leads must be a list")
        values["mention_leads"] = [checked_id(lead, SLACK_USER_SHAPE, "slack.mention_leads", LOCAL_FILE)
                                   for lead in leads]
    drive = data.get("drive")
    if drive is not None:
        mapping(drive, "drive", (), ("folder_id", "account_hint"))
        if drive.get("folder_id") is not None:
            values["drive_folder"] = checked_id(drive["folder_id"], DRIVE_FOLDER_SHAPE,
                                                   "drive.folder_id", LOCAL_FILE)
        if drive.get("account_hint") is not None:
            try:
                values["account_hint"] = string(drive["account_hint"])
            except ConfigError as exc:
                raise LocalConfigError(f"{LOCAL_FILE}: drive.account_hint must be a nonempty string") from exc
    calendar = data.get("calendar")
    if calendar is not None:
        values["calendar"] = parse_calendar(calendar)
    search = data.get("drive_search")
    if search is not None:
        values["drive_search"] = parse_drive_search(search)
    return values


def calendar_config(values, environ):
    """Merge the `calendar` block with environment overrides; None when no calendar is configured."""
    calendar = values.pop("calendar", None)
    if environ.get(ENV_CALENDAR) or environ.get(ENV_CALENDAR_TITLES):
        calendar = dict(calendar or {})
    if calendar is None:
        return None
    if environ.get(ENV_CALENDAR):
        calendar["calendar_id"] = checked_id(environ[ENV_CALENDAR], CALENDAR_ID_SHAPE, "Calendar ID", ENV_CALENDAR)
    if environ.get(ENV_CALENDAR_TITLES):
        titles = [title for title in environ[ENV_CALENDAR_TITLES].split(",") if title.strip()]
        calendar["title_patterns"] = filters(titles, "Calendar title patterns", ENV_CALENDAR_TITLES,
                                             lambda value: title_pattern(value, ENV_CALENDAR_TITLES))
    if not calendar.get("title_patterns") and not calendar.get("recurring_event_ids"):
        raise LocalConfigError(
            f"The calendar source needs at least one calendar.title_patterns or calendar.recurring_event_ids "
            f"entry in {LOCAL_FILE} (or {ENV_CALENDAR_TITLES}); otherwise every event would match"
        )
    return CalendarConfig(**calendar)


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
        except UnicodeDecodeError:
            raise LocalConfigError(f"{LOCAL_FILE}: expected UTF-8 text") from None
    if environ.get(ENV_DRIVE):
        values["drive_folder"] = checked_id(environ[ENV_DRIVE], DRIVE_FOLDER_SHAPE, "Drive folder ID", ENV_DRIVE)
    if environ.get(ENV_SLACK):
        values["slack_channel"] = checked_id(environ[ENV_SLACK], SLACK_CHANNEL_SHAPE, "Slack channel ID", ENV_SLACK)
    if ENV_SLACK_ORCA in environ:
        values["slack_orca_target"] = checked_id(environ[ENV_SLACK_ORCA], SLACK_ORCA_SHAPE,
                                                 "slack.orca_target", ENV_SLACK_ORCA)
    values["calendar"] = calendar_config(values, environ)
    return LocalConfig(team, **values)
