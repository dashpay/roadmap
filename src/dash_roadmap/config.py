
"""Load and validate the public team and release configuration."""

import math
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import yaml

TEAM = re.compile(r"[a-z0-9][a-z0-9-]{0,31}", re.ASCII)
REPO_PATTERN = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+"
REPO = re.compile(REPO_PATTERN, re.ASCII)
PR_KEY = re.compile(rf"({REPO_PATTERN})#([1-9][0-9]{{0,18}})", re.ASCII)
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", re.ASCII)
SLUG = re.compile(r"[a-z0-9][a-z0-9._-]*", re.ASCII)
DECISIONS_ORIGIN = "https://decisions.services.dash.org"


class ConfigError(ValueError):
    """The team configuration is invalid."""


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ConfigError(f"Invalid or duplicate YAML key: {key!r}")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


@dataclass(frozen=True)
class TeamConfig:
    team: str
    display_name: str
    github: dict
    pr_hygiene: dict
    active_release: str
    active_gates: list[str]
    releases: dict
    decisions: dict = field(default_factory=dict)
    overlay: dict = field(default_factory=dict)

    @property
    def repos(self):
        return self.github["repos"]


def require(condition, message):
    if not condition:
        raise ConfigError(message)


def validate_team(team):
    require(isinstance(team, str) and TEAM.fullmatch(team), "Invalid team ID")
    return team


def repo_name(value):
    require(isinstance(value, str) and REPO.fullmatch(value), f"Invalid repository: {value!r}")
    require(value.split("/")[1] not in {".", ".."}, f"Invalid repository: {value!r}")
    return value.lower()


def pr_identity(value):
    match = PR_KEY.fullmatch(value) if isinstance(value, str) else None
    require(match, f"Invalid PR key: {value!r}")
    return repo_name(match[1]), int(match[2])


def https_url(value):
    value = string(value)
    url = urlsplit(value)
    require(
        url.scheme == "https" and url.hostname and url.netloc == url.hostname
        and re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)+", url.hostname)
        and not url.query and not url.fragment and value.startswith(f"https://{url.hostname}")
        and re.fullmatch(r"https://[a-z0-9.-]+(?:/[A-Za-z0-9._~-]*)*", value)
        and not {".", ".."}.intersection(url.path.split("/")),
        "Expected a canonical HTTPS URL",
    )
    return url


def object_keys(value, required, optional=()):
    require(isinstance(value, dict), "Expected a mapping")
    expected = set(required.split())
    require(expected <= value.keys() <= expected | set(optional),
            f"Invalid mapping keys: missing {sorted(expected - value.keys())}, "
            f"unknown {sorted(value.keys() - expected - set(optional))}")
    return value


def string(value):
    require(isinstance(value, str) and bool(value.strip()) and value == value.strip()
            and not re.search(r"[\x00-\x1f\x7f]", value), "Expected a nonempty string")
    return value


def positive_int(value):
    require(type(value) is int and value > 0, "Expected a positive integer")
    return value


def sequence(value):
    require(isinstance(value, list), "Expected a list")
    return value


def strings(value, *, nonempty=False):
    result = [string(item) for item in sequence(value)]
    require(not nonempty or result, "Expected a nonempty list")
    require(len(result) == len({item.casefold() for item in result}), "Duplicate list entry")
    return result


def target_date(value):
    if value is not None:
        value = string(value)
        require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), "Expected a YYYY-MM-DD date")
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise ConfigError(f"Invalid date: {value}") from exc
    return value


def read_yaml(file, team):
    try:
        data = yaml.load(file.read_text(encoding="utf-8"), Loader=UniqueLoader)
        require(isinstance(data, dict) and type(data.get("schema_version")) is int
                and data["schema_version"] == 1 and data.get("team") == team,
                "Expected schema version 1 and matching team")
        return data
    except (OSError, UnicodeError, yaml.YAMLError, ValueError) as exc:
        raise ConfigError(f"{file.name}: {exc}") from exc


def validate_settings(config):
    object_keys(config, "schema_version team display_name github pr_hygiene", ("decisions",))
    string(config["display_name"])
    github = object_keys(config["github"],
                         "org primary_repo repos")
    require(LOGIN.fullmatch(string(github["org"])), "Invalid GitHub organization")
    primary = repo_name(github["primary_repo"])
    require(primary.split("/")[0] == github["org"].lower(), "Primary repository must belong to the organization")
    repos = {}
    for repo in sequence(github["repos"]):
        object_keys(repo, "name tracked_branches milestone_prefixes")
        name = repo_name(repo["name"])
        require(name not in repos, f"Duplicate repository: {name}")
        strings(repo["tracked_branches"])
        strings(repo["milestone_prefixes"])
        repos[name] = repo
    require(primary in repos, "Primary repository is not configured")
    github.update(primary_repo=primary, repos=repos)

    hygiene = object_keys(config["pr_hygiene"], "base_url dashboard_url", ("max_snapshot_age_hours", "max_missing_prs_abs", "max_missing_prs_pct"))
    base, dashboard = (https_url(hygiene[key]) for key in ("base_url", "dashboard_url"))
    require(base.path in {"", "/"} and base.hostname == dashboard.hostname,
            "PR Hygiene requires an HTTPS origin and dashboard on the same host")
    age = hygiene.setdefault("max_snapshot_age_hours", 3)
    require(type(age) in (int, float) and 0 < age <= 876000 and math.isfinite(age),
            "Invalid PR Hygiene max snapshot age")
    positive_int(hygiene.setdefault("max_missing_prs_abs", 10))
    pct = hygiene.setdefault("max_missing_prs_pct", 10.0)
    require(type(pct) in (int, float) and 0 < pct <= 100, "Invalid PR Hygiene missing PR percentage")
    decisions = object_keys(config.setdefault("decisions", {}), "",
                            ("enabled", "base_url"))
    require(type(decisions.setdefault("enabled", False)) is bool, "Invalid Decisions enabled flag")
    https_url(decisions.setdefault("base_url", DECISIONS_ORIGIN))

def validate_releases(data):
    object_keys(data, "schema_version team active_release active_gates releases")
    releases, gates, milestones = {}, {}, set()
    overlay_gates, overlay_epics = {}, set()
    active = string(data["active_release"])
    active_gates = strings(data["active_gates"], nonempty=True)
    lead = None
    for release in sequence(data["releases"]):
        object_keys(release, "id milestone theme target_date gates", ("protocol", "branches", "lead", "qa"))
        release_id = string(release["id"])
        require(SLUG.fullmatch(release_id) and release_id not in releases,
                f"Invalid or duplicate release: {release_id}")
        milestone = string(release["milestone"])
        require(milestone not in milestones, f"Duplicate milestone: {milestone}")
        milestones.add(milestone)
        string(release["theme"])
        strings(release.get("branches", []))
        target_date(release["target_date"])
        if "qa" in release:
            qa = object_keys(release["qa"], "url max_age_hours")
            https_url(qa["url"])
            positive_int(qa["max_age_hours"])
        if release.get("protocol") is not None:
            positive_int(release["protocol"])
        if release_id == active or "lead" in release:
            release_lead = release.get("lead")
            require(isinstance(release_lead, str) and LOGIN.fullmatch(release_lead), "Invalid release lead")
            if release_id == active:
                lead = release_lead
        release_gates = []
        for gate in sequence(release["gates"]):
            object_keys(gate, "name target_date blocking", ("label", "epics"))
            name = string(gate["name"])
            require(name.casefold() not in {existing.casefold() for existing in gates},
                    f"Duplicate gate: {name}")
            target_date(gate["target_date"])
            require(type(gate["blocking"]) is bool, f"Invalid blocking flag: {name}")
            is_active = name in active_gates
            require(not is_active or "label" in gate and "epics" in gate, f"Missing active gate overlay: {name}")
            label = string(gate.get("label", name))
            require(len(label) <= 20, f"Gate label is too long: {name}")
            slug = re.sub(r"[^a-z0-9]+", "-", label.casefold()).strip("-")
            gate_id = f"{release_id}/{slug}"
            require(slug and gate_id not in overlay_gates, f"Invalid or duplicate gate ID: {gate_id}")
            gate_epics = strings(gate.get("epics", []))
            require(all(re.fullmatch(r"R-[1-9][0-9]{0,9}", key, re.ASCII) for key in gate_epics)
                    and overlay_epics.isdisjoint(gate_epics), f"Invalid or duplicate gate epic: {name}")
            overlay_epics.update(gate_epics)
            gate_fields = {key: value for key, value in gate.items() if key not in {"label", "epics"}}
            release_gates.append(gate_fields)
            gates[name] = {**gate_fields, "release": release_id}
            overlay_gates[gate_id] = gates[name] | {
                "id": gate_id, "label": label, "active": is_active, "epics": gate_epics,
            }
        releases[release_id] = {key: value for key, value in release.items() if key != "lead"} | {"gates": release_gates}
    require(active in releases, f"Unknown active release: {active}")
    require(all(gate in gates and gates[gate]["release"] == active for gate in active_gates),
            "Active gate must belong to the active release")

    return releases, {"lead": lead, "gates": overlay_gates}


def load_team(team, root=Path(".")):
    directory = Path(root) / "teams" / validate_team(team)
    config = read_yaml(directory / "config.yml", team)
    release_data = read_yaml(directory / "releases.yml", team)
    validate_settings(config)
    releases, overlay = validate_releases(release_data)
    return TeamConfig(team, config["display_name"], config["github"], config["pr_hygiene"],
                      release_data["active_release"], release_data["active_gates"], releases,
                      config["decisions"], overlay)
