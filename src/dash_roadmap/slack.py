"""Post a rendered digest to Slack so its untrusted text never passes through the calling agent."""

import json
import os
import re
import subprocess
from contextlib import suppress
from http.client import HTTPException
from selectors import EVENT_READ, DefaultSelector
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, build_opener
from uuid import uuid4

from .digest import (
    MAX_SLACK_THREAD_CHUNKS,
    ORCA_EVIDENCE_LIMIT,
    SLACK_THREAD_LIMIT,
    serialize_card,
    size,
    validate_orca_card,
)
from .local_config import SLACK_ORCA_SHAPE
from .pr_hygiene import RejectRedirects

API = "https://slack.com/api/chat.postMessage"
ENV_TOKEN = "DASH_ROADMAP_SLACK_BOT_TOKEN"
TIMEOUT = 20
MAX_RESPONSE_BYTES = 256 * 1024
TS = re.compile(r"[0-9]{1,12}\.[0-9]{1,12}", re.ASCII)
ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)


class SlackError(ValueError):
    """Slack rejected the message or returned an unusable response."""


def slack_token(environ=None):
    token = (os.environ if environ is None else environ).get(ENV_TOKEN)
    if not token:
        raise SlackError(f"Set {ENV_TOKEN} to the DashPM Slack bot token")
    if not re.fullmatch(r"[\x21-\x7e]+", token):
        raise SlackError("The Slack bot token has an invalid format")
    return token


def http_post(url, headers, body, limit):
    request = Request(url, data=body, headers=headers, method="POST")
    try:
        with build_opener(RejectRedirects()).open(request, timeout=TIMEOUT) as response:
            if response.status != 200:
                raise SlackError(f"Unexpected Slack HTTP status: {response.status}")
            data = response.read(limit + 1)
    except HTTPError as exc:
        # Only the numeric status: reason phrases and bodies are remote text.
        code = exc.code if type(exc.code) is int else "unknown"
        raise SlackError(f"Slack HTTP error {code}") from None
    except (OSError, HTTPException):
        raise SlackError("Slack request failed") from None
    if len(data) > limit:
        raise SlackError(f"Slack response exceeds {limit} bytes")
    return data


def redact(channel):
    return f"{channel[:1]}…"


def send_message(payload, channel, token):
    body = json.dumps({"channel": channel, **payload}).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"}
    raw = http_post(API, headers, body, MAX_RESPONSE_BYTES)
    try:
        reply = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SlackError("Slack returned an invalid response") from exc
    if not isinstance(reply, dict):
        raise SlackError("Slack returned an invalid response")
    if reply.get("ok") is not True:
        code = reply.get("error")
        # Slack error codes are short snake_case words; anything else is not echoed.
        code = code if isinstance(code, str) and ERROR_CODE.fullmatch(code) else "unknown_error"
        raise SlackError(f"Slack API error: {code}")
    if (not isinstance(reply.get("ts"), str) or not TS.fullmatch(reply["ts"])
            or reply.get("channel") != channel):
        raise SlackError("Slack returned an invalid response")
    return {"ok": True, "channel_redacted": redact(channel), "ts": reply["ts"], "chars": len(payload["text"])}


def post_digest(payload, channel, token, evidence=()):
    """Validate the whole native Slack digest before posting either message."""
    blocks = payload.get("blocks")
    if (not isinstance(blocks, list) or not 1 <= len(blocks) <= 50
            or not isinstance(payload.get("text"), str) or not 1 <= len(payload["text"]) <= 4000
            or len(evidence) > MAX_SLACK_THREAD_CHUNKS
            or any(not isinstance(text, str) or not 1 <= size(text) <= SLACK_THREAD_LIMIT for text in evidence)):
        raise SlackError("Invalid Slack digest payload")
    for block in blocks:
        if block["type"] == "section":
            entries = block.get("fields", [block.get("text")])
            maximum = 2000 if "fields" in block else 3000
        elif block["type"] == "header":
            entries, maximum = [block["text"]], 150
        elif block["type"] == "context":
            entries, maximum = block["elements"], 3000
        elif block["type"] == "divider":
            continue
        else:
            raise SlackError("Invalid Slack digest block")
        if not 1 <= len(entries) <= 10 or any(not 1 <= len(entry["text"]) <= maximum for entry in entries):
            raise SlackError("Invalid Slack digest block text")

    main = send_message(payload, channel, token)
    sent = 0
    for text in evidence:
        try:
            send_message({"text": text, "thread_ts": main["ts"], "parse": "none", "link_names": False,
                          "unfurl_links": False, "unfurl_media": False}, channel, token)
        except SlackError:
            return main | {"ok": False, "error_code": "slack_reply_failed", "main_posted": True,
                           "evidence_attempted": True, "evidence_posted": False, "evidence_chunks_posted": sent}
        sent += 1
    return main | {"main_posted": True, "evidence_attempted": bool(evidence),
                   "evidence_posted": bool(evidence), "evidence_chunks_posted": sent}


ORCA_REF_TS = re.compile(r"[0-9]+(?:\.[0-9]+)?", re.ASCII)
ORCA_STDOUT_LIMIT = 1024 * 1024
ORCA_TIMEOUT = 60


def validate_slack_message_ref(ref, expected_team, expected_channel, *, expected_thread_ts=None):
    if not isinstance(ref, str) or ref.startswith("-") or len(ref) > 256 or "%" in ref:
        return False
    parts = ref.split(":")
    if len(parts) not in {4, 5} or parts[:3] != ["slack", expected_team, expected_channel]:
        return False
    thread = parts[3]
    dm_root = expected_channel.startswith("D") and thread == expected_channel
    if dm_root and len(parts) != 5:
        return False
    if not dm_root and ORCA_REF_TS.fullmatch(thread) is None:
        return False
    return ((len(parts) == 4 or ORCA_REF_TS.fullmatch(parts[4]) is not None)
            and (expected_thread_ts is None or expected_thread_ts == thread))


class OrcaResponseUncertain(ValueError):
    """Orca may have accepted a post before it returned an unusable envelope."""


class OrcaSlackClient:
    def __init__(self, command=None):
        self.command = command or os.environ.get("ORCA_CLI_COMMAND") or "orca"

    def post(self, target, flag, path):
        args = [self.command, "slack", "post", target, flag, str(path), "--json"]
        try:
            process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError:
            return {}
        deadline = monotonic() + ORCA_TIMEOUT
        output = bytearray()
        with process:
            try:
                with DefaultSelector() as selector:
                    selector.register(process.stdout, EVENT_READ, True)
                    selector.register(process.stderr, EVENT_READ, False)
                    while selector.get_map():
                        events = selector.select(max(0, deadline - monotonic()))
                        if not events or monotonic() >= deadline:
                            raise OrcaResponseUncertain from None
                        for key, _ in events:
                            read_limit = min(65536, ORCA_STDOUT_LIMIT + 1 - len(output)) if key.data else 65536
                            data = os.read(key.fd, read_limit)
                            if not data:
                                selector.unregister(key.fileobj)
                            elif key.data:
                                output.extend(data)
                                if len(output) > ORCA_STDOUT_LIMIT:
                                    raise OrcaResponseUncertain from None
                returncode = process.wait(timeout=max(0, deadline - monotonic()))
                if returncode < 0:
                    raise OrcaResponseUncertain
                if returncode:
                    return {}
                envelope = json.loads(output)
            except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
                raise OrcaResponseUncertain from None
            finally:
                if process.poll() is None:
                    process.kill()
        if not isinstance(envelope, dict):
            raise OrcaResponseUncertain
        return envelope


def orca_result(envelope):
    result = envelope.get("result")
    return result if isinstance(result, dict) else {}


def orca_ref(result):
    target = result.get("target")
    return target.get("ref") if isinstance(target, dict) else None


def post_orca_slack(state, target, card, evidence, *, client=None):
    """Send one card and, only with verified coordinates, one evidence reply."""
    if not SLACK_ORCA_SHAPE.fullmatch(target):
        raise SlackError("Invalid configured Orca Slack target")
    chars = validate_orca_card(card)
    evidence_size = size(evidence)
    if evidence_size > ORCA_EVIDENCE_LIMIT or (evidence and not evidence.strip()):
        raise SlackError("Invalid Orca evidence payload")

    _, team, channel = target.split(":")
    run = uuid4().hex
    card_file, evidence_file = f"outbox/card-{run}.json", f"outbox/evidence-{run}.md"
    counts = {"card_blocks": len(card["blocks"]) + 1 + ("subtitle" in card), "card_chars": chars,
              "evidence_bytes": evidence_size}
    pending = {"ok": False, "main_posted": False, "evidence_attempted": False, "evidence_posted": False}
    client = client or OrcaSlackClient()
    written = []
    try:
        state.write_text(card_file, serialize_card(card))
        written.append(card_file)
        if evidence:
            state.write_text(evidence_file, evidence)
            written.append(evidence_file)
        invalid = pending | {"error_code": "slack_invalid_post_ref", "main_posted": "uncertain"}
        try:
            envelope = client.post(target, "--card-file", state.team_root / card_file)
        except OrcaResponseUncertain:
            return invalid
        if envelope.get("ok") is not True:
            return pending | {"error_code": "slack_error"}
        result = orca_result(envelope)
        if result.get("queued") is True:
            return pending | {"error_code": "slack_main_queued_unverifiable", "main_posted": True, "main_queued": True}
        ref = orca_ref(result)
        if not validate_slack_message_ref(ref, team, channel):
            return invalid
        known = pending | counts | {"main_ref": ref, "main_posted": True, "main_queued": False}
        if not evidence:
            return known | {"ok": True, "evidence_queued": False}
        failure = known | {"error_code": "slack_reply_failed", "evidence_attempted": True}
        try:
            reply = client.post(ref, "--text-file", state.team_root / evidence_file)
        except OrcaResponseUncertain:
            return failure | {"evidence_posted": "uncertain"}
        if reply.get("ok") is not True:
            return failure
        result = orca_result(reply)
        reply_ref = orca_ref(result)
        main_parts = ref.split(":")
        thread_ts = main_parts[4] if main_parts[3] == channel else main_parts[3]
        if result.get("queued") is True or not validate_slack_message_ref(
                reply_ref, team, channel, expected_thread_ts=thread_ts):
            return failure | {"evidence_posted": "uncertain"}
        return known | {"ok": True, "evidence_attempted": True, "evidence_posted": True,
                        "evidence_queued": False, "evidence_ref": reply_ref}
    finally:
        for path in written:
            # An already accepted message must retain its outcome even if local cleanup fails.
            with suppress(OSError, ValueError):
                state.unlink(path)
