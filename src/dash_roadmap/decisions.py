"""Read and scope team-visible decisions without using personal CLI state."""

import json
import os
import pwd
import re
import stat
import subprocess
from collections import defaultdict
from contextlib import suppress
from datetime import UTC, datetime
from http.client import HTTPException, IncompleteRead
from pathlib import Path
from queue import Empty, Queue
from selectors import EVENT_READ, DefaultSelector
from shutil import which
from threading import Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from .config import DECISIONS_ORIGIN, ConfigError, repo_name
from .pr_hygiene import RejectRedirects, isoformat, timestamp

TRUSTED_DECISIONS_ORIGINS = frozenset({DECISIONS_ORIGIN})
ORIGIN = re.compile(r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
                    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*", re.ASCII)
DECISION_ID = re.compile(r"D-[1-9][0-9]{0,9}", re.ASCII)
VISIBLE_ASCII = re.compile(r"[\x21-\x7e]+")
CURSOR = re.compile(r"[\x20-\x7e]+")
LEVELS = ("critical", "high", "medium", "low")
LEVEL_RANK = {value: rank for rank, value in enumerate(LEVELS)}
HIGH_SEVERITY_LEVELS = frozenset({"critical", "high"})
STATUS_RANK = {"needsYou": 0, "grading": 1}
CLOSED_STATES = ("decided", "closed", "resolved", "withdrawn", "archived", "superseded", "cancelled")
STATUSES = ",".join(STATUS_RANK)
MAX_RESPONSE_BYTES = MAX_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_PAGES = 20
REQUEST_TIMEOUT = 15
TOTAL_TIMEOUT = 30


def DECISION_SORT_KEY(item):
    return (LEVEL_RANK[item["level"]], STATUS_RANK[item["status"]],
            not item["blocks_release"], int(item["id"][2:]))


class InvalidResponse(ValueError):
    """The decisions provider returned an invalid wire payload."""


class DecisionsUnavailable(ValueError):
    """The decisions provider could not complete the read."""


READ_ERRORS = (OSError, HTTPException, subprocess.SubprocessError, DecisionsUnavailable)


def remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def trusted_origins(environ):
    extra = environ.get("DASH_ROADMAP_DECISIONS_TRUSTED_ORIGIN", "")
    if len(extra) <= 261 and ORIGIN.fullmatch(extra):
        return TRUSTED_DECISIONS_ORIGINS | {extra}
    return TRUSTED_DECISIONS_ORIGINS


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InvalidResponse
    return result


def invalid_constant(_):
    raise InvalidResponse


def decode_json(data):
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise InvalidResponse from exc


def read_http_body(response):
    if response.status != 200:
        raise DecisionsUnavailable
    raw = response.headers.get("Content-Length")
    if raw is not None and not re.fullmatch(r"[0-9]{1,19}", raw):
        raise InvalidResponse
    length = int(raw) if raw is not None else None
    if length is not None and length > MAX_RESPONSE_BYTES:
        raise InvalidResponse
    try:
        data = response.read(MAX_RESPONSE_BYTES + 1)
    except IncompleteRead as exc:
        raise InvalidResponse from exc
    if len(data) > MAX_RESPONSE_BYTES or (length is not None and length != len(data)):
        raise InvalidResponse
    return data


class DecisionsHttpClient:
    list_key = "items"
    has_team_missing = False

    def __init__(self, origin, token, environ):
        if origin not in trusted_origins(environ) or not VISIBLE_ASCII.fullmatch(token):
            raise DecisionsUnavailable
        self.origin = origin
        self.token = token
        self.opener = build_opener(ProxyHandler({}), RejectRedirects())

    def get(self, path, query, deadline):
        url = self.origin + path
        if query:
            url += "?" + urlencode(query)
        request = Request(url, headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
                          method="GET")
        result = Queue(maxsize=1)

        def read():
            try:
                with self.opener.open(request, timeout=min(REQUEST_TIMEOUT, remaining(deadline))) as response:
                    remaining(deadline)
                    data = read_http_body(response)
                result.put((data, None))
            except HTTPError as exc:
                with suppress(OSError):
                    exc.close()
                result.put((None, DecisionsUnavailable()))
            except Exception as exc:
                result.put((None, exc))

        # An inactivity timeout alone cannot cap DNS, TLS, or a response that trickles bytes.
        remaining(deadline)
        Thread(target=read, daemon=True).start()
        try:
            data, error = result.get(timeout=remaining(deadline))
        except Empty as exc:
            raise TimeoutError from exc
        if error is not None:
            raise error
        return decode_json(data)

    def page(self, cursor, deadline):
        query = {"status": STATUSES, "limit": 100}
        if cursor is not None:
            query["cursor"] = cursor
        return self.get("/api/v1/decisions", query, deadline)

    def roadmap(self, deadline):
        return self.get("/api/v1/roadmap", None, deadline)


def local_homes(environ):
    return {Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(), Path.home().resolve(),
            Path(environ.get("HOME", str(Path.home()))).resolve()}


def isolated_home(environ):
    raw = environ.get("DASH_ROADMAP_DECISIONS_ISOLATED_HOME")
    if not raw:
        return None
    try:
        path = Path(raw)
        if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
            return None
        homes = local_homes(environ)
        personal = [home / "Library/Application Support/org.dash.prstatus/decisions" for home in homes]
        if environ.get("DECISIONS_HOME"):
            personal.append(Path(environ["DECISIONS_HOME"]).expanduser())
        if path in homes or any(
            path.is_relative_to(other.resolve()) or other.resolve().is_relative_to(path) for other in personal
        ):
            return None
        # A dedicated profile must not alias an existing personal store or have pending filings.
        for root, dirs, files in os.walk(path, onerror=raise_walk_error):
            for name in (*dirs, *files):
                entry = Path(root) / name
                info = entry.lstat()
                if (name.casefold() == "restricted" or stat.S_ISLNK(info.st_mode)
                        or (name in files and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
                    return None
                if name.casefold() == "outbox" and (not entry.is_dir() or any(entry.iterdir())):
                    return None
        return path
    except (OSError, RuntimeError, ValueError, KeyError):
        return None


def raise_walk_error(error):
    raise error


def run_cli(args, *, env, deadline):
    remaining(deadline)
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, env=env) as process:
        output = bytearray()
        try:
            with DefaultSelector() as selector:
                selector.register(process.stdout, EVENT_READ)
                while selector.select(remaining(deadline)):
                    data = os.read(process.stdout.fileno(), min(65536, MAX_OUTPUT_BYTES + 1 - len(output)))
                    if not data:
                        break
                    output.extend(data)
                    if len(output) > MAX_OUTPUT_BYTES:
                        raise InvalidResponse
                else:
                    raise TimeoutError
            if process.wait(timeout=remaining(deadline)):
                raise DecisionsUnavailable
        finally:
            if process.poll() is None:
                process.kill()
    return decode_json(output)


class IsolatedDecideCliClient:
    list_key = "decisions"
    has_team_missing = True

    def __init__(self, home, environ):
        self.home = home
        self.env = {"PATH": environ.get("PATH", os.defpath),
                    "HOME": environ.get("HOME", str(Path.home()))}

    def invoke(self, args, deadline):
        # An alternate installation is required when PATH points at a personal Cargo binary.
        executable = which("decide", path=self.env["PATH"])
        if executable is not None:
            binary = Path(executable).resolve()
            homes = local_homes(self.env)
            if any(binary == (home / ".cargo/bin/decide").resolve() for home in homes):
                raise DecisionsUnavailable
            executable = str(binary)
        if executable is None:
            raise DecisionsUnavailable
        return run_cli([executable, "--home", str(self.home), *args, "--json"], env=self.env, deadline=deadline)

    def page(self, cursor, deadline):
        args = ["list", "--status", STATUSES, "--limit", "100"]
        if cursor is not None:
            args.append(f"--cursor={cursor}")
        return self.invoke(args, deadline)

    def roadmap(self, deadline):
        return self.invoke(["epic", "list"], deadline)


def mapping(value):
    if not isinstance(value, dict):
        raise InvalidResponse
    return value


def sequence(value):
    if not isinstance(value, list):
        raise InvalidResponse
    return value


def optional_string(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise InvalidResponse
    value.encode("utf-8")
    return value


def repo(value):
    try:
        return repo_name(value)
    except ConfigError as exc:
        raise InvalidResponse from exc


def issue_identity(target):
    number = target.get("number")
    if type(number) is not int or number <= 0:
        raise InvalidResponse
    return repo(target.get("repo")), number


def effective_level(view, decision):
    if "level" in view:
        level = view["level"]
    else:
        importance = mapping(decision.get("importance", {}))
        overridden = importance.get("overridden")
        level = importance.get("level")
        if overridden is not None:
            level = mapping(overridden).get("level")
        elif level is None:
            level = view.get("computedLevel")
    if level not in LEVELS:
        raise InvalidResponse
    return level


def blocking_links(view, decision):
    links = []
    for link in sequence(view.get("links", decision.get("links", []))):
        if mapping(link).get("direction") != "blocks":
            continue
        target = mapping(link.get("target"))
        kind = target.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            raise InvalidResponse
        if kind not in ("pullRequest", "issue", "epic"):
            continue
        name, number = issue_identity(target)
        clean = {"kind": kind, "repo": name, "number": number}
        if "release" in target:
            if type(target["release"]) is not bool:
                raise InvalidResponse
            clean["release"] = target["release"]
        links.append({"direction": "blocks", "target": clean})
    return links


def parse_decision(view, origin):
    decision = mapping(mapping(view).get("decision"))
    visibility = decision.get("visibility")
    if visibility in ("restricted", "local"):
        return None
    identifier = decision.get("id")
    if visibility != "team" or not isinstance(identifier, str) or not DECISION_ID.fullmatch(identifier):
        raise InvalidResponse
    state = mapping(decision.get("status")).get("state")
    if state in CLOSED_STATES:
        return None
    if not isinstance(state, str) or state not in STATUS_RANK:
        raise InvalidResponse

    question = optional_string(decision.get("question"))
    irreversible = decision.get("cannotBeUndone", False)
    if question is None or type(irreversible) is not bool:
        raise InvalidResponse
    project = decision.get("project")
    frees = mapping(view.get("frees", decision.get("frees", {})))
    for value in frees.values():
        if type(value) is not int or value < 0:
            raise InvalidResponse
    result = {
        "id": identifier, "url": f"{origin}/#/d/{identifier}", "question": question,
        "level": effective_level(view, decision), "status": state,
        "project": repo(project) if project is not None else None,
        "decider": optional_string(decision.get("decider")),
        "cannot_be_undone": irreversible, "links": blocking_links(view, decision),
        "frees_prs": frees.get("pullRequests", 0), "frees_epics": frees.get("epics", 0),
    }
    for field, wire in (("due_at", "dueAt"), ("created_at", "createdAt"), ("updated_at", "updatedAt")):
        value = optional_string(decision.get(wire))
        if value is not None:
            timestamp(value)
        result[field] = value
    return result


def read_pages(client, origin, deadline):
    cursor, seen, items = None, set(), {}
    keys = {client.list_key, "nextCursor"}
    if client.has_team_missing:
        keys.add("teamMissing")
    for _ in range(MAX_PAGES):
        page = mapping(client.page(cursor, deadline))
        if page.keys() != keys:
            raise InvalidResponse
        if client.has_team_missing:
            if page["teamMissing"] is True:
                raise DecisionsUnavailable
            if page["teamMissing"] is not False:
                raise InvalidResponse
        for view in sequence(page[client.list_key]):
            item = parse_decision(view, origin)
            if item is not None:
                if item["id"] in items:
                    raise InvalidResponse
                items[item["id"]] = item
        cursor = page["nextCursor"]
        if cursor is None:
            return items
        if not isinstance(cursor, str) or not CURSOR.fullmatch(cursor) or cursor in seen:
            raise InvalidResponse
        seen.add(cursor)
    raise InvalidResponse


def parse_anchors(payload, approved):
    root = mapping(payload)
    if not {"categories", "uncategorized"} <= root.keys():
        raise InvalidResponse
    epics = list(sequence(root["uncategorized"]))
    for category in sequence(root["categories"]):
        mapping(mapping(category).get("category"))
        epics.extend(sequence(category.get("epics")))
    anchors = defaultdict(set)
    for epic_view in epics:
        epic = mapping(mapping(epic_view).get("epic"))
        if "anchor" not in epic:
            raise InvalidResponse
        references = sequence(mapping(epic_view.get("inTheWay")).get("decisions"))
        if any(not isinstance(identifier, str) for identifier in references):
            raise InvalidResponse
        if epic["anchor"] is not None:
            identity = issue_identity(mapping(epic["anchor"]))
            for identifier in approved.keys() & set(references):
                anchors[identifier].add(identity)
    return anchors


def read_decisions(settings, *, environ=None, now=None):
    """Fetch approved decisions and separately collect best-effort anchor enrichment."""
    environ = os.environ if environ is None else environ
    source, origin = settings.get("provider", "http"), settings.get("base_url", DECISIONS_ORIGIN)
    result = {
        "available": False, "anchors_available": False, "source": source, "base_url": None,
        "fetched_at": None, "error": "decisions_disabled", "open_count": 0,
        "active_blocking_count": 0, "other_scoped_open_count": 0, "items": [],
    }
    if not settings.get("enabled"):
        return result
    if origin not in trusted_origins(environ):
        return result | {"error": "decisions_untrusted_origin"}
    result["base_url"] = origin
    if source == "isolated_cli":
        home = isolated_home(environ)
        if home is None:
            return result | {"error": "decisions_unconfigured"}
        client = IsolatedDecideCliClient(home, environ)
    elif source == "http":
        token = environ.get("DASH_ROADMAP_DECISIONS_TOKEN", "")
        if not VISIBLE_ASCII.fullmatch(token):
            return result | {"error": "decisions_unconfigured"}
        client = DecisionsHttpClient(origin, token, environ)
    else:
        return result | {"error": "decisions_unconfigured"}

    deadline = monotonic() + TOTAL_TIMEOUT
    try:
        items = read_pages(client, origin, deadline)
        remaining(deadline)
    except READ_ERRORS:
        return result | {"error": "decisions_unavailable"}
    except ValueError:
        return result | {"error": "decisions_invalid_response"}

    try:
        anchors = parse_anchors(client.roadmap(deadline), items)
        remaining(deadline)
    except (*READ_ERRORS, ValueError):
        anchors = None
    if anchors is not None:
        for identifier, identities in anchors.items():
            items[identifier]["anchors"] = sorted(identities)
    return result | {"available": True, "anchors_available": anchors is not None, "error": None,
                     "fetched_at": isoformat(now or datetime.now(UTC)), "items": list(items.values())}


def status_category(config, epic):
    return next((category for category, statuses in config.status_mapping.items()
                 if epic["status"] in statuses), None)


def active_epic(config, epic):
    return epic["gate"] in config.active_gates and status_category(config, epic) not in {"done", "ignored"}


def scope_decisions(result, config, epics, active_release_pr_keys):
    """Link only verified epics and rank active blockers separately from other scoped decisions."""
    primary = config.github["primary_repo"]
    epic_by_issue = {(primary, epic["issue_number"]): epic for epic in epics if epic["issue_number"] is not None}
    epics_by_key = {epic["key"]: epic for epic in epics}
    epics_by_pr = defaultdict(set)
    for epic in epics:
        for pr in epic["linked_prs"]:
            epics_by_pr[pr["key"]].add(epic["key"])
    blockers, others = [], []
    for original in result["items"]:
        item = original.copy()
        anchors = {(name.lower(), number) for name, number in item.pop("anchors", ())}
        epic_keys = {epic_by_issue[anchor]["key"] for anchor in anchors if anchor in epic_by_issue}
        if item["project"] is not None:
            item["project"] = item["project"].lower()
        scoped = item["project"] in config.repos or bool(epic_keys)
        pr_keys, links = set(), []
        blocks_release = False
        for link in item.get("links", ()):
            if link["direction"] != "blocks":
                continue
            target = link["target"]
            name, number = target["repo"].lower(), target["number"]
            if target["kind"] == "epic":
                epic = epic_by_issue.get((name, number))
                if epic is None:
                    continue
                epic_keys.add(epic["key"])
                blocks_release |= (target.get("release") is True and epic["release"] == config.active_release
                                   and status_category(config, epic) not in {"done", "ignored"})
            elif target["kind"] == "pullRequest":
                key = f"{name}#{number}"
                pr_keys.add(key)
                epic_keys.update(epics_by_pr[key])
            scoped |= name in config.repos
            links.append(link | {"target": target | {"repo": name}})
        if not scoped:
            continue
        blocks_active_gate = (blocks_release or bool(pr_keys & active_release_pr_keys)
                              or any(active_epic(config, epics_by_key[key]) for key in epic_keys))
        item.update(links=links, epic_keys=sorted(epic_keys), pr_keys=sorted(pr_keys),
                    blocks_release=blocks_release, blocks_active_gate=blocks_active_gate)
        (blockers if blocks_active_gate else others).append(item)
    return result | {"open_count": len(blockers) + len(others), "active_blocking_count": len(blockers),
                     "other_scoped_open_count": len(others),
                     "items": sorted(blockers, key=DECISION_SORT_KEY) + sorted(others, key=DECISION_SORT_KEY)}
