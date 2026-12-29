
"""Fetch and validate the three read-only PR Hygiene snapshot endpoints."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import https_url, pr_identity, repo_name

ENDPOINTS = ("repos", "prs", "people")
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.(\d{1,9}))?(?:Z|[+-]\d\d:\d\d)")


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_endpoint(base, endpoint):
    request = Request(f"{base.rstrip('/')}/api/v1/{endpoint}", headers={"Accept": "application/json"})
    with build_opener(RejectRedirects()).open(request, timeout=15) as response:
        if response.status != 200:
            raise ValueError(f"Unexpected HTTP status: {response.status}")
        return json.load(response)


def timestamp(value):
    match = TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError("Expected an ISO timestamp with timezone")
    precision = (match[1] or "").ljust(9, "0")
    try:
        return datetime.fromisoformat(value).astimezone(UTC), precision[6:]
    except OverflowError as exc:
        raise ValueError("Timestamp is out of range in UTC") from exc


def isoformat(time):
    return time.astimezone(UTC).isoformat().replace("+00:00", "Z")


def nanoseconds(value):
    """Nanoseconds since the epoch, keeping the sub-microsecond digits `datetime` drops."""
    moment, extra = timestamp(value)
    delta = moment - datetime(1970, 1, 1, tzinfo=UTC)
    micros = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    return micros * 1_000 + int(extra)


def age_hours(generated_at, since):
    """Whole hours a PR has spent in its stage at snapshot time, rounded down."""
    if since is None:
        return None
    return (nanoseconds(generated_at) - nanoseconds(since)) // (3_600 * 10**9)


@dataclass
class HygieneSnapshot:
    generated_at: str | None = None
    endpoint_timestamps: dict = field(default_factory=lambda: dict.fromkeys(ENDPOINTS))
    available: bool = False
    stale_repos: set = field(default_factory=set)
    expired_repos: set = field(default_factory=set)
    mixed_snapshots: bool = False
    error: str | None = None
    repo_data: dict = field(default_factory=dict)
    prs: dict = field(default_factory=dict)
    people: dict = field(default_factory=dict)

    def metadata(self):
        return {
            "available": self.available, "generated_at": self.generated_at,
            "endpoint_timestamps": self.endpoint_timestamps, "stale_repos": sorted(self.stale_repos),
            "expired_repos": sorted(self.expired_repos), "mixed_snapshots": self.mixed_snapshots,
            "error": self.error,
        }

    def repo_available(self, repo):
        return self.available and repo not in self.stale_repos and repo not in self.expired_repos

    def expire(self, now, max_age_hours):
        """Apply the age limit again at `now`: a feed can cross it between being read and being used."""
        if not self.available:
            return
        window = (now - timedelta(hours=max_age_hours), "000"), (now, "000")

        def outdated(value):
            return value is None or not window[0] <= timestamp(value) <= window[1]

        self.expired_repos.update(repo for repo, row in self.repo_data.items() if outdated(row.get("data_as_of")))
        endpoints = [name for name, value in self.endpoint_timestamps.items() if value and outdated(value)]
        if endpoints:
            self.available = False
            self.error = "PR Hygiene endpoint timestamps outside the allowed age: " + ", ".join(endpoints)

    def lookup(self, key):
        if not self.repo_available(key[0]):
            return None, "pr_hygiene_unavailable"
        row = self.prs.get(key)
        return (row, None) if row is not None else (None, "missing_from_pr_hygiene")


def hygiene_degradation_reasons(state, *, include_github=True):
    """Identify incomplete shared inputs that prevent trustworthy hygiene derivation."""
    hygiene = state["pr_hygiene"]
    reasons = []
    if not hygiene.get("available"):
        reasons.append("PR Hygiene snapshot unavailable")
    if hygiene.get("mixed_snapshots"):
        reasons.append("mixed snapshot timestamps")
    stale, expired = len(hygiene.get("stale_repos", ())), len(hygiene.get("expired_repos", ()))
    if stale or expired:
        reasons.append(f"{stale} stale and {expired} expired repositories")
    missing = hygiene.get("missing_prs_count", 0)
    legacy_missing = type(missing) is int and missing > 0
    if hygiene.get("missing_prs_exceeded", legacy_missing) is True:
        reasons.append(f"{missing} GitHub PRs missing from PR Hygiene")
    errors = len(state.get("github_read_errors", {}))
    if include_github and errors:
        reasons.append(f"{errors} incomplete GitHub reads")
    return reasons


def rows(data, key):
    values = data.get(key)
    if not isinstance(values, list) or not all(isinstance(row, dict) for row in values):
        raise ValueError(f"Invalid {key} collection")
    return values


def collect_endpoints(base, fetch, snapshot):
    failures, payload = [], {}
    with ThreadPoolExecutor(max_workers=len(ENDPOINTS)) as pool:
        pending = {name: pool.submit(fetch, base, name) for name in ENDPOINTS}
        for name, future in pending.items():
            try:
                raw = future.result()
                if not isinstance(raw, dict):
                    raise TypeError("Expected a snapshot object")
                timestamp(raw.get("generated_at"))
                snapshot.endpoint_timestamps[name] = raw["generated_at"]
                rows(raw, name)
                payload[name] = raw
            except (OSError, TypeError, ValueError, HTTPException) as exc:
                failures.append(f"/{name}: {type(exc).__name__}")
    return payload, failures


def validate_pr(row):
    key = pr_identity(row.get("key"))
    if repo_name(row.get("repo")) != key[0] or type(row.get("number")) is not int or row["number"] != key[1]:
        raise ValueError("PR key disagrees with repo or number")
    if not isinstance(row.get("stage"), str) or not row["stage"]:
        raise ValueError("Missing PR stage")
    for key_name in ("engine_state", "lateness", "next_action", "since"):
        if row.get(key_name) is not None and not isinstance(row[key_name], str):
            raise ValueError(f"Invalid PR {key_name}")
    for key_name in ("objectors", "blockers"):
        values = row.get(key_name)
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError(f"Invalid PR {key_name}")
    asks = rows(row, "asks")
    for ask in asks:
        if (not isinstance(ask.get("area"), str) or not isinstance(ask.get("approvers"), list)
                or not all(isinstance(login, str) for login in ask["approvers"])):
            raise ValueError("Invalid PR review ask")
    return key


def read_snapshot(settings, repos, *, fetch=fetch_endpoint, now=None):
    base = settings["base_url"]
    https_url(base)
    snapshot = HygieneSnapshot()
    payload, failures = collect_endpoints(base, fetch, snapshot)
    now = now or datetime.now(UTC)
    oldest = now - timedelta(hours=settings["max_snapshot_age_hours"])
    timestamps = {name: timestamp(value) for name, value in snapshot.endpoint_timestamps.items() if value}
    if len(set(timestamps.values())) > 1:
        failures.append("PR Hygiene endpoints have mixed snapshot timestamps")
        snapshot.mixed_snapshots = True
    elif len(timestamps) == len(ENDPOINTS):
        snapshot.generated_at = snapshot.endpoint_timestamps["repos"]
    expired_endpoints = [name for name, stamp in timestamps.items() if not oldest <= stamp[0] <= now]
    if expired_endpoints:
        failures.append("PR Hygiene endpoint timestamps outside the allowed age: " + ", ".join(expired_endpoints))
    try:
        for name in ("prs", "people"):
            reported = payload.get(name, {}).get("stale_repos", [])
            if not isinstance(reported, list):
                raise TypeError("Invalid stale repository list")
            snapshot.stale_repos.update(repo for repo in map(repo_name, reported) if repo in repos)
        mixed_repos = set()
        for row in payload.get("repos", {}).get("repos", []):
            repo = repo_name(row.get("repo"))
            if repo not in repos:
                continue
            if repo in snapshot.repo_data or type(row.get("stale")) is not bool:
                raise ValueError("Invalid or duplicate PR Hygiene repository")
            snapshot.repo_data[repo] = row
            if row["stale"] or row.get("fetch_error") or row.get("engine_state_available") is False:
                snapshot.stale_repos.add(repo)
            stamp = timestamp(row.get("data_as_of")) if row.get("data_as_of") is not None else None
            if stamp is None or not oldest <= stamp[0] <= now:
                snapshot.expired_repos.add(repo)
            elif repo not in snapshot.stale_repos and "repos" in timestamps and stamp != timestamps["repos"]:
                mixed_repos.add(repo)
        if mixed_repos:
            failures.append("PR Hygiene repository timestamps differ from the snapshot: " + ", ".join(sorted(mixed_repos)))
            snapshot.mixed_snapshots = True
        snapshot.stale_repos.update(set(repos) - snapshot.repo_data.keys())
        if not failures:
            for row in payload["prs"]["prs"]:
                key = validate_pr(row)
                if key in snapshot.prs:
                    raise ValueError("Duplicate PR Hygiene pull request")
                snapshot.prs[key] = row
            for row in payload["people"]["people"]:
                login = row.get("login")
                if not isinstance(login, str) or not login or login.casefold() in snapshot.people:
                    raise ValueError("Invalid or duplicate PR Hygiene person")
                wip = row.get("wip")
                if not isinstance(wip, dict) or any(type(count) is not int or count < 0 for count in wip.values()):
                    raise ValueError("Invalid PR Hygiene work in progress")
                for repo in wip:
                    repo_name(repo)
                for owed in rows(row, "owes"):
                    pr_identity(owed.get("pr"))
                snapshot.people[login.casefold()] = row
    except (TypeError, ValueError) as exc:
        failures.append(f"Invalid PR Hygiene data: {exc}")

    snapshot.available = not failures
    snapshot.error = "; ".join(failures) or None
    return snapshot
