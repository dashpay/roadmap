"""Sanitize and render text, links and sections for the roadmap card."""

import html
import os
import re
import unicodedata
from dataclasses import dataclass

from .config import ConfigError, https_url, pr_identity, repo_name
from .decisions import trusted_origins
from .drive_transcripts import FILE_ID, GOOGLE_DOC, SHA256
from .local_config import DRIVE_FOLDER_SHAPE
from .register import RECORD_ID
from .slack_blocks import MESSAGE_OPTIONS

DEFAULT_DASHBOARD = "https://pr-hygiene.services.dash.org/"
NEUTRALIZE = str.maketrans({"*": "＊", "_": "＿", "~": "～", "\x60": "｀", "\u2028": " ", "\u2029": " "})
MARKDOWN = re.compile(r"([\\[\]()|])")
SCHEME = re.compile(r"\b([a-z][a-z0-9+.-]{1,15})://", re.I)
MAILTO = re.compile(r"\bmailto:", re.I)
EMAIL = re.compile(r"\b([a-z0-9._%+-]+)@([a-z0-9.-]+\.[a-z]{2,})\b", re.I)
WWW = re.compile(r"\bwww\.", re.I)
DOMAIN = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:com|org|net|io|dev|app|ai|co|me|gg|tv|info|biz|edu|gov|xyz|site|online|"
    r"cloud|tech|services|test|example|invalid|uk|de|fr|ca|au|jp|ch|nl|eu|pl|ru)\b", re.I,
)
TRUNCATED = "… [truncated; see local state]"


def unlinked_text(value):
    value = "" if value is None else str(value)
    # Preserve ordinary word boundaries, including tabs and line breaks in verified quotes.
    value = "".join(
        char for char in value
        if char in "\t\n" or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
    )
    value = SCHEME.sub(r"\1∶//", value)
    value = MAILTO.sub("mailto∶", value)
    value = EMAIL.sub(r"\1＠\2", value)
    value = WWW.sub("www․", value)
    return DOMAIN.sub(lambda match: match[0].replace(".", "․"), value)


def plain(value, *, target="slack", multiline=False):
    value = unlinked_text(value).translate(NEUTRALIZE)
    if not multiline:
        value = " ".join(value.split())
    if target == "slack":
        return html.escape(value, quote=False)
    value = value.replace("<", "‹").replace(">", "›")
    if target == "plain":
        return value
    if target == "markdown":
        return MARKDOWN.sub(r"\\\1", value)
    raise ValueError("Unknown digest text target")


def clip(value, limit):
    value = " ".join(str(value).split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


@dataclass(frozen=True)
class TrustedLink:
    url: str
    label: str

    def render(self, target, label=None):
        label = plain(self.label if label is None else label, target=target)
        if target == "plain":
            return label
        return f"[{label}]({self.url})" if target == "markdown" else f"<{self.url}|{label.replace('|', '｜')}>"


def github_link(repo, number, kind, label=None):
    try:
        repo = repo_name(repo)
    except ConfigError:
        return None
    if type(number) is int and number > 0:
        return TrustedLink(f"https://github.com/{repo}/{kind}/{number}", label or f"#{number}")
    return None


def pr_link(repo, number):
    return github_link(repo, number, "pull", f"{repo}#{number}")


def issue_link(repo, number):
    return github_link(repo, number, "issues")


def pr_reference(key):
    try:
        return pr_link(*pr_identity(key))
    except (ConfigError, ValueError, TypeError):
        return None


def hygiene_link(url):
    https_url(url)
    return TrustedLink(url, "PR Hygiene")


def register_link(origin, identifier):
    if (origin in trusted_origins(os.environ) and isinstance(identifier, str)
            and RECORD_ID.fullmatch(identifier)):
        return TrustedLink(f"{origin}/#/{identifier[0].lower()}/{identifier}", identifier)
    return None


def register_page(origin, page):
    pages = {"roadmap": ("/#/roadmap", "Roadmap"), "decisions": ("/", "Decisions")}
    if origin in trusted_origins(os.environ) and page in pages:
        path, label = pages[page]
        return TrustedLink(origin + path, label)
    return None


def drive_doc_link(file_id, active_cursor_files):
    entry = active_cursor_files.get(file_id)
    if entry and entry.get("mime_type") == GOOGLE_DOC and DRIVE_FOLDER_SHAPE.fullmatch(file_id):
        return TrustedLink(f"https://docs.google.com/document/d/{file_id}", "Meeting notes")
    return None


@dataclass(frozen=True)
class Prose:
    value: str
    multiline: bool = False

    def render(self, target, limit):
        value = str(self.value or "")
        shortened = limit is not None and limit < len(value)
        excerpt = value[:limit].rstrip() if shortened else value
        return plain(excerpt, target=target, multiline=self.multiline) + (
            " " + plain(TRUNCATED, target=target) if shortened else "")


@dataclass(frozen=True)
class Proof:
    identifier: str
    digest: str
    start: int
    end: int

    def validate(self):
        if (not FILE_ID.fullmatch(self.identifier) or not SHA256.fullmatch(self.digest)
                or type(self.start) is not int or type(self.end) is not int or not 0 <= self.start < self.end):
            raise ValueError("Invalid transcript proof")

    def render(self, hash_length):
        self.validate()
        return f"`{self.identifier}`, chars {self.start}..{self.end}, `sha256:{self.digest[:hash_length]}`"


@dataclass(frozen=True)
class Row:
    parts: tuple
    lower_priority: bool = False

    def render(self, target, limit=None, hash_length=64):
        return "".join(
            part.render(target, limit) if isinstance(part, Prose) else
            part.render(target) if isinstance(part, TrustedLink) else
            part.render(hash_length) if isinstance(part, Proof) else part
            for part in self.parts
        )

    def bounded(self, target, maximum, measure, hash_length=64, *, excerpt=True):
        full = self.render(target, hash_length=hash_length)
        if measure(full) <= maximum:
            return full
        if not excerpt:
            return None
        result = self.render(target, 0, hash_length)
        if measure(result) > maximum:
            return None
        low, high = 1, max((len(str(part.value)) for part in self.parts if isinstance(part, Prose)), default=0)
        while low <= high:
            middle = (low + high) // 2
            candidate = self.render(target, middle, hash_length)
            if measure(candidate) <= maximum:
                result, low = candidate, middle + 1
            else:
                high = middle - 1
        return result


def mrkdwn(value):
    return {"type": "mrkdwn", "text": value, "verbatim": True}


def slack_section(text):
    return {"type": "section", "text": mrkdwn(text)}


def slack_context(text):
    return {"type": "context", "elements": [mrkdwn(text)]}


def slack_disclosure(title, children, empty):
    return {"type": "container", "width": "standard", "title": {"type": "plain_text", "text": title},
            "is_collapsible": True, "default_collapsed": True,
            "child_blocks": children or [slack_section(empty)]}


def transcript_link(citation, active_files):
    identifier = citation["transcript_file_id"]
    if doc := drive_doc_link(identifier, active_files):
        return doc
    if identifier in active_files and DRIVE_FOLDER_SHAPE.fullmatch(identifier):
        return TrustedLink(f"https://drive.google.com/file/d/{identifier}/view", "Transcript")
    return None


def native_message(text, blocks):
    return {"text": text, "blocks": blocks, **MESSAGE_OPTIONS}
