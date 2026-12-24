"""Read and parse team-visible decisions over HTTP."""

import json
import re
from contextlib import suppress
from http.client import HTTPException, IncompleteRead
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from .config import DECISIONS_ORIGIN, ConfigError, repo_name
from .pr_hygiene import RejectRedirects, timestamp

TRUSTED_DECISIONS_ORIGINS = frozenset({DECISIONS_ORIGIN})
ORIGIN = re.compile(r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
                    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*", re.ASCII)
DECISION_ID = re.compile(r"D-[1-9][0-9]{0,9}", re.ASCII)
VISIBLE_ASCII = re.compile(r"[\x21-\x7e]+")
CURSOR = re.compile(r"[\x20-\x7e]+")
LEVELS = ("critical", "high", "medium", "low")
STATUS_RANK = {"needsYou": 0, "grading": 1}
CLOSED_STATES = ("decided", "closed", "resolved", "withdrawn", "archived", "superseded", "cancelled")
STATUSES = ",".join(STATUS_RANK)
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
REQUEST_TIMEOUT = 15


class InvalidResponse(ValueError):
    """The decisions provider returned an invalid wire payload."""


class DecisionsUnavailable(ValueError):
    """The decisions provider could not complete the read."""


READ_ERRORS = (OSError, HTTPException, DecisionsUnavailable)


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
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise InvalidResponse from exc
    return value


def repo(value):
    try:
        return repo_name(value)
    except ConfigError as exc:
        raise InvalidResponse from exc


def issue_identity(target):
    number = target.get("number")
    if type(number) is not int or not 0 < number < 10**19:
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
