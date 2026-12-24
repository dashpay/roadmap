"""Post a rendered digest to Slack so its untrusted text never passes through the calling agent."""

import json
import os
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from .pr_hygiene import RejectRedirects
from .slack_blocks import MESSAGE_OPTIONS, InvalidBlocks, validate_message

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


def post_digest(payload, channel, token, evidence=(), *, before_send=None):
    """Validate the whole native Slack digest before posting either message."""
    if not isinstance(evidence, (list, tuple)):
        raise SlackError("Invalid Slack evidence replies")
    try:
        validate_message(payload, parent=True)
        for reply in evidence:
            validate_message(reply)
    except InvalidBlocks as exc:
        raise SlackError(str(exc)) from None

    if before_send is not None:
        before_send()

    main = send_message(payload | MESSAGE_OPTIONS, channel, token)
    sent = 0
    for reply in evidence:
        try:
            send_message(reply | MESSAGE_OPTIONS | {"thread_ts": main["ts"]}, channel, token)
        except SlackError:
            return main | {"ok": False, "error_code": "slack_reply_failed", "main_posted": True,
                           "evidence_attempted": True, "evidence_posted": False, "evidence_chunks_posted": sent}
        sent += 1
    return main | {"main_posted": True, "evidence_attempted": bool(evidence),
                   "evidence_posted": bool(evidence), "evidence_chunks_posted": sent}
