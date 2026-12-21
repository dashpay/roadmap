
"""Render a deterministic Slack payload or Markdown from a local snapshot."""

import html
import json
import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .config import (
    DECISIONS_ORIGIN,
    ConfigError,
    TeamConfig,
    https_url,
    pr_identity,
    repo_name,
)
from .decisions import DECISION_ID, DECISION_SORT_KEY, status_category, trusted_origins
from .drive_transcripts import FILE_ID, GOOGLE_DOC, SHA256
from .local_config import DRIVE_FOLDER_SHAPE
from .pr_hygiene import hygiene_degradation_reasons, timestamp
from .sync import in_scope_prs

LIMIT = 3900
PROJECT = re.compile(r"https://github\.com/orgs/[A-Za-z0-9][A-Za-z0-9-]*/projects/[1-9][0-9]*")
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
DRIFT_LABELS = {"on_plan": "On plan", "slipping": "Slipping", "blocked": "Blocked", "off_plan": "Off plan",
                "scope_shift": "Scope shift"}
DRIFT_SUMMARY = 160
DRIFT_QUOTE = 120
DRIFT_EVIDENCE = 2


def plain(value, *, target="slack", multiline=False):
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
    value = DOMAIN.sub(lambda match: match[0].replace(".", "․"), value)
    value = value.translate(NEUTRALIZE)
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


def canonical_pr_url(key):
    try:
        repo, number = pr_identity(key)
        return f"https://github.com/{repo}/pull/{number}"
    except (ConfigError, ValueError):
        return None


def clip(value, limit):
    value = " ".join(str(value).split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def link(url, label, markdown):
    return f"[{label}]({url})" if markdown else f"<{url}|{label}>"


def valid_timestamp(value):
    try:
        timestamp(value)
    except ValueError:
        return None
    return value


def freshness(state):
    hygiene = state["pr_hygiene"]
    generated = valid_timestamp(hygiene.get("generated_at"))
    warning = hygiene_degradation_reasons(state)
    if warning:
        return "Warning: " + ", ".join(warning) + ". Dependent actions and summaries are suppressed."
    missing = hygiene.get("missing_prs_count", 0)
    freshness = f"PR Hygiene as of {generated}" if generated else "PR Hygiene timestamp unavailable"
    if type(missing) is int and missing > 0:
        freshness += f" ({missing} newly opened PRs pending next scrape)"
    return freshness


def decisions_warning(state):
    decisions = state.get("decisions")
    return bool(decisions is not None and not decisions.get("available")
                and decisions.get("error") != "decisions_disabled")


def drift_line(finding, safe, markdown):
    evidence = []
    for citation in finding["citations"][:DRIFT_EVIDENCE]:
        if citation["type"] == "snapshot":
            url = canonical_pr_url(citation["pr_key"])
            label = safe(citation["pr_key"])
            detail = safe(citation["stage"] or "unknown stage")
            if citation["age_hours"] is not None:
                detail += f", {int(citation['age_hours'])}h"
            evidence.append(f"{link(url, label, markdown) if url else label} ({detail})")
        else:
            quote = safe(clip(citation["quote"], DRIFT_QUOTE))
            evidence.append(f"“{quote}” ({safe(clip(citation['speaker'], 60))})")
    hidden = len(finding["citations"]) - DRIFT_EVIDENCE
    if hidden > 0:
        evidence.append(f"+{hidden} more")
    label = DRIFT_LABELS[finding["classification"]]
    return (f"• {label}: {safe(clip(finding['summary'], DRIFT_SUMMARY))} · Next: "
            f"{safe(clip(finding['recommended_action'], DRIFT_SUMMARY))} · Evidence: {'; '.join(evidence)}")


def body_lines(state, markdown, drift=()):
    def safe(value):
        return plain(value, target="markdown" if markdown else "slack")

    bold = "**" if markdown else "*"
    active = set(state["active_gates"])
    for gate in state["gates"]:
        if gate["name"] not in active:
            continue
        detail = f"{safe(gate['epics_done'])}/{safe(gate['epics_total'])} done"
        if gate["target_date"]:
            detail += f", target {safe(gate['target_date'])}"
        yield f"{bold}{safe(gate['name'])}{bold} · {detail}", True
        for epic in state["epics"]:
            if epic["gate"] == gate["name"]:
                status = safe(epic["status"] or "Status unset")
                health = safe(epic["derived_health"])
                yield f"• {safe(epic['title'])} · {status} · {health}", False
    if state["recommended_actions"]:
        yield f"{bold}Recommended actions{bold}", True
        for action in state["recommended_actions"]:
            prs = []
            for key in action["pr_keys"][:3]:
                url = canonical_pr_url(key)
                if url:
                    prs.append(link(url, safe(key), markdown))
            suffix = f" · {', '.join(prs)}" if prs else ""
            if action["actors"]:
                suffix += f" · {', '.join(safe(actor) for actor in action['actors'])}"
            yield f"• {safe(action['summary'])}{suffix}", False
    if drift:
        yield f"{bold}{safe('Meeting & standup drift')}{bold}", True
        for finding in drift:
            yield drift_line(finding, safe, markdown), False
    freshness = state.get("board_freshness")
    if freshness is not None:
        linked = count(freshness["linked_in_scope_prs"])
        total = count(freshness["total_in_scope_prs"])
        stale = count(freshness["stale_health_epics_count"])
        yield f"Board freshness · {linked}/{total} in-scope PRs linked · {stale} epics with stale Health", False
    if state["unmapped_prs"]:
        yield f"{bold}Unmapped PRs ({len(state['unmapped_prs'])}){bold}", True
        for pr in state["unmapped_prs"]:
            url = canonical_pr_url(pr["key"])
            label = safe(pr["key"])
            reference = link(url, label, markdown) if url else label
            yield f"• {reference} · {safe(pr['title'])} · {safe(pr['stage'] or 'unknown')}", False


def size(text):
    return len(text.encode("utf-8"))


def render(state, format_="slack", *, dashboard_url=DEFAULT_DASHBOARD, drift=None):
    """Render the digest; `drift` is the `(findings, warnings, ...)` result of `load_verified_drift`."""
    if format_ not in {"slack", "markdown", "json"}:
        raise ValueError("Unknown digest format")
    markdown = format_ == "markdown"
    if not PROJECT.fullmatch(state["project_url"]):
        raise ValueError("Invalid canonical GitHub Project URL")
    https_url(dashboard_url)
    if state["pr_hygiene"].get("dashboard_url", dashboard_url) != dashboard_url:
        raise ValueError("Snapshot PR Hygiene dashboard does not match the configured URL")
    bold = "**" if markdown else "*"
    release = plain(str(state["active_release"])[:80], target="markdown" if markdown else "slack")
    team = plain(str(state["team"])[:32], target="markdown" if markdown else "slack")
    header = f"{bold}{team} roadmap · {release}{bold}\n{plain(freshness(state), target="markdown" if markdown else "slack")}"
    findings, drift_warnings = (drift[0], drift[1]) if drift else ((), ())
    if drift_warnings:
        header += "\n" + plain("Drift warning: " + "; ".join(drift_warnings) + ".", target="markdown" if markdown else "slack")
    if decisions_warning(state):
        header += "\nDecisions register unavailable."
    footer = " · ".join((link(state["project_url"], "Roadmap Project", markdown),
                         link(dashboard_url, "PR Hygiene dashboard", markdown)))
    budget = LIMIT - 1 - size(header) - size(footer) - size("\n\n\n\n")
    if budget < 0:
        raise ValueError("Digest header and footer exceed the message budget")
    selected, omitted = [], 0
    lines = body_lines(state, markdown, findings)
    for line, heading in lines:
        cost = size(line) + bool(selected)
        if cost > budget:
            omitted = 1 + sum(1 for _ in lines)
            break
        selected.append((line, heading))
        budget -= cost
    if omitted:
        while selected and selected[-1][1]:
            heading, _ = selected.pop()
            budget += size(heading) + bool(selected)
            omitted += 1
        line = f"… {omitted} additional lines omitted"
        if size(line) + bool(selected) <= budget:
            selected.append((line, False))
    middle = "\n".join(line for line, _ in selected)
    text = "\n\n".join([header, middle, footer] if middle else [header, footer])
    if format_ == "json":
        return {"text": text, "parse": "none", "link_names": False, "unfurl_links": False, "unfurl_media": False}
    return text


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Snapshot count must be a nonnegative integer")
    return value


TOTALS = ("open_prs", "linked_prs", "unmapped_prs", "unknown_prs")


def pr_counts(state):
    """All-PR totals recorded by sync; legacy snapshots report only the tracked subset, named as such."""
    totals = state.get("totals")
    if totals is not None:
        if not isinstance(totals, dict) or set(totals) != set(TOTALS):
            raise ValueError("Snapshot totals are invalid")
        return {key: count(totals[key]) for key in TOTALS}
    prs = {}
    for epic in state["epics"]:
        for pr in epic["linked_prs"]:
            prs.setdefault(pr["key"], pr)
    linked = len(prs)
    unmapped = {pr["key"] for pr in state["unmapped_prs"]}
    for pr in state["unmapped_prs"]:
        prs.setdefault(pr["key"], pr)
    return {"tracked_open_prs": len(prs), "linked_prs": linked, "unmapped_prs": len(unmapped),
            "unknown_prs": sum(pr["hygiene_status"] == "unknown" for pr in prs.values())}


def summary(state, drift=None):
    """Fixed status codes and integer counts only, safe to hand to a host-privileged agent.

    No titles, logins, quotes, warnings text, or model prose are included.
    """
    active = set(state["active_gates"])
    gates = [gate for gate in state["gates"] if gate["name"] in active]
    findings, drift_warnings, rejected = drift if drift else ((), (), 0)
    warnings = int(bool(hygiene_degradation_reasons(state))) + int(decisions_warning(state)) + len(drift_warnings)
    return {
        "team": state["team"], "status": "warning" if warnings else "ok", **pr_counts(state),
        "epics_done": sum(count(gate["epics_done"]) for gate in gates),
        "epics_total": sum(count(gate["epics_total"]) for gate in gates),
        "drift_verified_count": len(findings), "drift_rejected_count": count(rejected),
        "warnings_count": warnings,
    }


ORCA_EVIDENCE_LIMIT = 11_500
SLACK_THREAD_LIMIT = 3_850
MAX_SLACK_THREAD_CHUNKS = 5
TRUNCATED = "… [truncated; see local state]"
JS_WHITESPACE = "\t\n\v\f\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def card_keys(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required) | set(optional):
        raise ValueError("Invalid Orca card keys")


def card_text(value, maximum):
    if not isinstance(value, str) or not 1 <= len(value.strip(JS_WHITESPACE)) <= maximum:
        raise ValueError("Invalid Orca card text")
    return value.strip(JS_WHITESPACE)


def card_array(value, maximum):
    if not isinstance(value, list) or not 1 <= len(value) <= maximum:
        raise ValueError("Invalid Orca card array size")
    return value


def card_url(value):
    value = card_text(value, 3000)
    # The URL parser used by Orca treats slashes and backslashes equivalently in HTTP(S) authorities.
    match = re.fullmatch(r"(https?):(.*)", re.sub(r"[\t\r\n]", "", value), re.I | re.S)
    if not match:
        raise ValueError("Invalid Orca card URL")
    url = urlsplit(f"{match[1]}://{match[2].replace(chr(92), '/').lstrip('/')}")
    host = url.hostname
    if not host or (not url.netloc.startswith("[") and re.search(r"[\s\x00-\x20#<>^|]", host)):
        raise ValueError("Invalid Orca card URL")
    _ = url.port
    return value


def validate_orca_card(card):
    """Check the supported Orca wire schema and return its fallback character estimate."""
    card_keys(card, ("title", "blocks"), ("subtitle",))
    estimate = len(card_text(card["title"], 150))
    if "subtitle" in card:
        estimate += 1 + len(card_text(card["subtitle"], 3000))
    for block in card_array(card["blocks"], 49 - ("subtitle" in card)):
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text":
            card_keys(block, ("type", "text"), ("muted",))
            if "muted" in block and block["muted"] is not True:
                raise ValueError("Orca text muted must be true when present")
            estimate += 2 + len(card_text(block["text"], 3000))
        elif kind == "fields":
            card_keys(block, ("type", "fields"))
            for pair in card_array(block["fields"], 10):
                card_keys(pair, ("label", "value"))
                cost = len(card_text(pair["label"], 2000)) + len(card_text(pair["value"], 2000)) + 3
                if cost > 2000:
                    raise ValueError("Orca field exceeds its character budget")
                estimate += cost
        elif kind == "divider":
            card_keys(block, ("type",))
            estimate += 4
        elif kind == "links":
            card_keys(block, ("type", "links"))
            for pair in card_array(block["links"], 25):
                card_keys(pair, ("label", "url"))
                estimate += 4 + len(card_text(pair["label"], 75)) + len(card_url(pair["url"]))
        else:
            raise ValueError("Unsupported Orca card block")
    if estimate > 39_000 or size(serialize_card(card)) > 256 * 1024:
        raise ValueError("Orca card exceeds its payload budget")
    return estimate


def serialize_card(card):
    return json.dumps(card, ensure_ascii=False)


@dataclass(frozen=True)
class TrustedLink:
    url: str
    label: str

    def render(self, target, label=None):
        label = plain(self.label if label is None else label, target=target)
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


def project_link(org, project_number):
    url = f"https://github.com/orgs/{org}/projects/{project_number}"
    if not PROJECT.fullmatch(url):
        raise ValueError("Invalid configured GitHub project")
    return TrustedLink(url, f"Roadmap Project #{project_number}")


def hygiene_link(url):
    https_url(url)
    return TrustedLink(url, "PR Hygiene")


def decision_link(origin, identifier):
    if origin in trusted_origins(os.environ) and DECISION_ID.fullmatch(identifier):
        return TrustedLink(f"{origin}/#/d/{identifier}", identifier)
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

    def render(self, hash_length):
        if (not FILE_ID.fullmatch(self.identifier) or not SHA256.fullmatch(self.digest)
                or type(self.start) is not int or type(self.end) is not int or not 0 <= self.start < self.end):
            raise ValueError("Invalid transcript proof")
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


def references(items):
    return tuple(part for item in items if item is not None for part in (" · ", item))


def epic_row(epic, repo, origin, project_number):
    issue = issue_link(repo, epic["issue_number"])
    parts = ("• ", Prose(epic["title"]), *references((issue,)), " · ",
             Prose(epic["status"] or "Status unset"), " · ", Prose(epic.get("derived_health") or "Unknown"))
    if epic.get("overdue"):
        parts += (f" · {count(epic['days_overdue'])}d overdue",)
    if epic.get("health_stale"):
        parts += (f" · Project #{project_number} Health still On Track",)
    if epic.get("changed_since_baseline"):
        parts += (" · Changed",)
    return Row(parts + references(decision_link(origin, identifier) for identifier in epic.get("open_decision_ids", ())))


def decision_row(decision, config, epics):
    origin = config.decisions.get("base_url", DECISIONS_ORIGIN)
    repo = config.github["primary_repo"]
    linked = [issue_link(repo, epics[key]["issue_number"]) for key in decision["epic_keys"] if key in epics]
    linked += [pr_reference(key) for key in decision["pr_keys"]]
    linked += [issue_link(link["target"]["repo"], link["target"]["number"])
               for link in decision.get("links", ())
               if link["direction"] == "blocks" and link["target"]["kind"] == "issue"]
    label = decision_link(origin, decision["id"]) or Prose(decision["id"])
    return Row(("• ", label, " · ", Prose(decision["question"]), *references(list(dict.fromkeys(linked))[:2])))


def drift_rows(finding, epic, repo, active_files):
    label = DRIFT_LABELS[finding["classification"]]
    citations = finding["citations"]
    prs = [pr_reference(citation["pr_key"]) for citation in citations if citation["type"] == "snapshot"]
    docs = [drive_doc_link(citation["transcript_file_id"], active_files)
            for citation in citations if citation["type"] == "transcript"]
    link = next((pr for pr in prs if pr), None) or (issue_link(repo, epic["issue_number"]) if epic else None)
    link = link or next((doc for doc in docs if doc), None)
    takeaway = Row(("• ", label, " · ", Prose(finding["recommended_action"]), *references((link,))))
    parts = ("• ", label, " · ", Prose(finding["summary"]), "\n  Next: ",
             Prose(finding["recommended_action"]), *references(prs))
    for citation in citations:
        if citation["type"] != "transcript":
            continue
        identifier = citation["transcript_file_id"]
        proof = Proof(identifier, citation["transcript_sha256"], citation["start_char"], citation["end_char"])
        parts += ("\n  “", Prose(citation["quote"], multiline=True), "” — ", Prose(citation["speaker"]),
                  " · ", proof, *references((drive_doc_link(identifier, active_files),)))
    return takeaway, Row(parts)


@dataclass
class DigestModel:
    snapshot: dict
    config: TeamConfig
    drift: object = None
    active_files: dict = field(default_factory=dict)

    def sections(self):
        state, config = self.snapshot, self.config
        repo = config.github["primary_repo"]
        project_number = config.github["project_number"]
        origin = config.decisions.get("base_url", DECISIONS_ORIGIN)
        epics = {epic["key"]: epic for epic in state["epics"]}
        active, outside, done = [], [], []
        for epic in epics.values():
            category = status_category(config, epic)
            if category == "ignored":
                continue
            changed = epic.get("changed_since_baseline")
            if epic["gate"] in state["active_gates"]:
                (done if category == "done" and not changed else active).append(
                    epic_row(epic, repo, origin, project_number))
            elif changed or (category != "done" and epic.get("derived_health") in {"At Risk", "Blocked"}):
                outside.append(epic_row(epic, repo, origin, project_number))
        scoped = state.get("decisions", {})
        decisions = [item for item in scoped.get("items", []) if item.get("blocks_active_gate") is True
                     and DECISION_ID.fullmatch(item["id"])]
        blockers = [decision_row(item, config, epics) for item in sorted(decisions, key=DECISION_SORT_KEY)]
        degraded = bool(hygiene_degradation_reasons(state))
        actions, secondary = [], []
        for action in state["recommended_actions"]:
            if action["kind"] in {"slot_capped", "unmapped_prs"} or degraded:
                continue
            priority = action["kind"] in {"merge_ready", "late_blocking_pr"}
            row = Row(("• ", Prose(action["summary"]), *references(pr_reference(key) for key in action["pr_keys"][:3])),
                      lower_priority=not priority)
            (actions if priority else secondary).append(row)
        findings = []
        for finding in self.drift[0] if self.drift else ():
            rows = drift_rows(finding, epics.get(finding.get("epic_key")), repo, self.active_files)
            findings.append((finding["classification"], *rows))
        slots = [Prose(f"{owner['login']} ({owner['active_prs']}/{owner['slot_limit']})")
                 for owner in state.get("owners", []) if owner.get("slot_capped")
                 and owner.get("slot_limit") and not degraded]
        if slots:
            secondary.append(Row(("• Review slot caps: ", *tuple(part for slot in slots for part in (slot, ", "))[:-1])))
        owners = Counter(pr.get("author") or "Unknown" for pr in state["unmapped_prs"])
        owner_rows = [Row(("• ", Prose(owner), f" ({total})"))
                      for owner, total in sorted(owners.items(), key=lambda pair: (-pair[1], pair[0].casefold(), pair[0]))]
        return active, outside, done, blockers, actions, secondary, findings, owner_rows


HEADINGS = {
    "attention": "More attention epics",
    "actions": "More recommended actions",
    "drift": "Verified meeting & standup drift",
    "decisions": "More active blocking decisions",
    "done_epics": "Collapsed done epics",
    "unmapped_owners": "Unmapped in-scope PRs by owner",
}
TRIM_ORDER = ("done_epics", "unmapped_owners", "secondary", "hashes", "decisions", "attention_actions", "drift")


def bold(value, target):
    marker = "**" if target == "markdown" else "*"
    return f"{marker}{value}{marker}"


@dataclass(frozen=True)
class PackedEvidence:
    chunks: tuple[str, ...]
    retained_counts: Counter
    omitted_counts: Counter


@dataclass(frozen=True)
class EvidenceModel:
    sections: dict
    notes: dict = field(default_factory=dict)

    def pack(self, target):
        direct = target == "slack"
        limit, cap = (SLACK_THREAD_LIMIT, 3400) if direct else (ORCA_EVIDENCE_LIMIT, 4000)
        candidates = [(category, row) for category in HEADINGS for row in self.sections.get(category, ())]
        totals = Counter(category for category, row in candidates)

        def footer(omitted, *, local_only=False):
            if not omitted:
                return ""
            detail = ", ".join(f"{omitted[key]} {key.replace('_', ' ')}" for key in HEADINGS if omitted[key])
            intro = "Full evidence exceeds thread budget; omitted" if local_only else "Omitted from thread"
            return f"{intro}: {detail}. See local drift-report.json and roadmap-state.json."

        reserve = size(footer(totals, local_only=True)) + 2

        def section_heading(category):
            heading = bold(plain(HEADINGS[category], target=target), target)
            if category in self.notes:
                heading += f" · {self.notes[category]}"
            return heading

        def layout(entries):
            chunks, current, previous = [], "", None
            for category, text in entries:
                heading = section_heading(category)
                separator = "\n\n" if current else ""
                addition = separator + heading + "\n" + text if previous != category else "\n" + text
                if size(current + addition) + reserve > limit:
                    if not direct or not current or len(chunks) + 1 == MAX_SLACK_THREAD_CHUNKS:
                        return None
                    chunks.append(current)
                    current, addition = "", heading + "\n" + text
                if size(current + addition) + reserve > limit:
                    return None
                current += addition
                previous = category
            return chunks + ([current] if current else [])

        def finish(chunks, entries):
            retained = Counter(category for category, _ in entries)
            omitted = totals - retained
            tail = footer(omitted, local_only=not chunks)
            if tail:
                if chunks:
                    chunks[-1] += "\n\n" + tail
                else:
                    chunks = [tail]
            return PackedEvidence(tuple(chunks), retained, omitted)

        def formatted(rows, hash_length=64, *, prefix_only=False):
            entries = []
            for category, row in rows:
                item_cap = min(cap, limit - reserve - size(section_heading(category)) - 1)
                text = row.bounded(target, item_cap, size, hash_length)
                if text:
                    entries.append((category, text))
                elif prefix_only:
                    break
            return entries

        if direct:
            retained = []
            for entry in formatted(candidates, prefix_only=True):
                if layout([*retained, entry]) is None:
                    break
                retained.append(entry)
            return finish(layout(retained), retained)

        hash_length = 64
        entries = formatted(candidates)
        chunks = layout(entries)
        for trim in TRIM_ORDER:
            if chunks is not None:
                break
            if trim == "hashes":
                hash_length = 16
            elif trim == "secondary":
                candidates = [(key, row) for key, row in candidates if not row.lower_priority]
            elif trim in {"done_epics", "unmapped_owners"}:
                candidates = [(key, row) for key, row in candidates if key != trim]
            else:
                categories = {"attention", "actions"} if trim == "attention_actions" else {trim}
                # Removing trailing items preserves ordering, including the decision rank.
                entries = formatted(candidates, hash_length)
                excess = [index for index, (key, _) in enumerate(entries) if key in categories]
                while excess and (chunks := layout(entries)) is None:
                    entries.pop(excess.pop())
                if chunks is None:
                    chunks = layout(entries)
                if chunks is not None:
                    break
                candidates = [(key, row) for key, row in candidates if key not in categories]
            entries = formatted(candidates, hash_length)
            chunks = layout(entries)
        return finish(chunks or [], entries if chunks else [])


def render_evidence_markdown(evidence):
    return evidence.pack("markdown")


def render_evidence_slack(evidence):
    return evidence.pack("slack")


def select_rows(rows, target, count_limit, char_limit):
    selected = []
    used = 0
    for prefix, row in rows:
        remaining = min(2200, char_limit - used - len(prefix) - 1)
        if len(selected) == count_limit or remaining <= 0:
            break
        text = row.bounded(target, remaining, len, excerpt=not selected or remaining == 2200)
        if text is None:
            break
        selected.append(prefix + text)
        used += len(prefix + text) + 1
    return selected


def overflow_label(packed, category, suffix=""):
    pieces = []
    retained, omitted = packed.retained_counts[category], packed.omitted_counts[category]
    if retained:
        pieces.append(f"+{retained} more{suffix} in thread")
    if omitted:
        unit = (" action" if omitted == 1 else " actions") if category == "actions" else ""
        pieces.append(f"+{omitted}{unit} in local state")
    return ", ".join(pieces)


def utc_clock(value):
    try:
        return timestamp(value)[0].strftime("%H:%M UTC")
    except ValueError:
        return None


def gate_fields(model):
    state = model.snapshot
    for gate in state["gates"]:
        if gate["name"] not in state["active_gates"]:
            continue
        done, total = count(gate["epics_done"]), count(gate["epics_total"])
        value = f"{done}/{total} done"
        if done and total:
            value += f" ({round(done / total * 100)}%)"
        days = gate["days_to_gate"]
        if type(days) is int and days < 0 and done < total:
            value += f" · 🔴 {-days}d overdue"
        elif any(epic["gate"] == gate["name"] and epic.get("derived_health") in {"Blocked", "At Risk"}
                 for epic in state["epics"]):
            value += " · 🟡 At Risk"
        label = plain(gate["name"], target="plain")
        yield {"label": label, "value": value}


def baseline_text(delta):
    baseline = delta.get("baseline_generated_at")
    if delta.get("baseline_kind") == "prior_day" and valid_timestamp(baseline):
        return f"Since {timestamp(baseline)[0].date().isoformat()}"
    if delta.get("baseline_kind") == "same_day" and (clock := utc_clock(baseline)):
        return f"Since earlier today ({clock})"
    return "First snapshot (baseline set)"


def board_text(state, pending, project_number):
    board = state.get("board_freshness", {})
    linked = board.get("linked_in_scope_prs")
    total = board.get("total_in_scope_prs")
    if linked is None or total is None:
        linked_prs, unmapped = in_scope_prs(state)
        linked, total = len(linked_prs), len(linked_prs) + len(unmapped)
    stale = board.get("stale_health_epics_count")
    stale_text = ("stale Health unavailable" if stale is None
                  else f"{stale} epics with stale Health on Project #{project_number}")
    percent = f" ({round(100 * linked / total)}%)" if total else ""
    overdue = board.get("overdue_epics_count")
    overdue_text = f" · {overdue} overdue" if overdue else ""
    return (f"Board freshness: {stale_text}{overdue_text} · {linked}/{total}{percent} in-scope PRs linked"
            + (f" · {pending} pending" if pending else ""))


def build_card(model, target):
    """Pack evidence before emitting any text that describes what the thread contains."""
    state, config = model.snapshot, model.config
    active, outside, done, blockers, actions, secondary, findings, owners = model.sections()
    heading = bold("Outside active gates (flagged)", target) + "\n"
    attention = [("", row) for row in active] + [(heading if i == 0 else "", row) for i, row in enumerate(outside)]
    attention_text = select_rows(attention, target, 8, 2400)
    decisions_text = select_rows([("", row) for row in blockers], target,
                                 config.decisions.get("max_items_in_digest", 5), 1190)
    # Drift keeps a full evidence entry whether or not its takeaway fits the card.
    drift_takeaways = [takeaway for category, takeaway, _ in findings if category != "on_plan"]
    action_rows = actions + drift_takeaways + secondary
    action_text = select_rows([("", row) for row in action_rows], target, 6, 1320)
    selected_actions = {id(row) for row in action_rows[:len(action_text)]}
    decisions = state.get("decisions", {})
    other = count(decisions.get("other_scoped_open_count", 0))
    evidence = EvidenceModel({
        "attention": [row for _, row in attention[len(attention_text):]],
        "actions": [row for row in actions + secondary if id(row) not in selected_actions],
        "drift": [proof for _, _, proof in findings], "decisions": blockers[len(decisions_text):],
        "done_epics": done, "unmapped_owners": owners,
    }, {"decisions": f"{other} other scoped open", "unmapped_owners": f"{len(state['unmapped_prs'])} PRs"})
    packed = render_evidence_markdown(evidence) if target == "markdown" else render_evidence_slack(evidence)

    degradation = hygiene_degradation_reasons(state)
    decisions_enabled = config.decisions.get("enabled")
    pending = max(count(state["pr_hygiene"].get("missing_prs_count", 0)),
                  count(state.get("board_freshness", {}).get("pending_hygiene_prs_count", 0)))
    hygiene_clock = utc_clock(state["pr_hygiene"].get("generated_at"))
    hygiene = f"PR Hygiene {hygiene_clock}" if hygiene_clock else "PR Hygiene timestamp unavailable"
    if degradation:
        hygiene = "⚠️ PR Hygiene incomplete — dependent actions suppressed"
    elif pending:
        hygiene += f" ({pending} PRs pending next scrape)"
    opened = f"{len(blockers)} active blocking · {other} other scoped"
    if decisions.get("available") is not True:
        opened = "Unavailable" if decisions_enabled else "Disabled"
    subtitle_parts = [state["generated_at"], hygiene, f"Decisions: {opened}"]
    if decisions.get("available") is True and state.get("active_release_pr_classification_complete") is False:
        subtitle_parts.append("Active PR scope incomplete")
    if model.drift and model.drift[1]:
        subtitle_parts.append("⚠️ Drift evidence incomplete")

    kpis = list(gate_fields(model))[:8] + [
        {"label": "Open Blocking Decisions", "value": opened},
        {"label": "Baseline Delta", "value": baseline_text(state.get("delta", {}))},
    ]
    action_unit = " action" if packed.retained_counts["actions"] == 1 else " actions"
    suffixes = {"decisions": " active blocking", "actions": action_unit}
    for category, lines in (("attention", attention_text), ("decisions", decisions_text), ("actions", action_text)):
        if label := overflow_label(packed, category, suffixes.get(category, "")):
            lines.append(label)
    if not attention_text:
        attention_text = ["No attention epics to display."]
    if decisions.get("available") is True:
        if not blockers:
            decisions_text.append(f"No active-release blocking decisions ({other} other scoped open).")
        elif other:
            decisions_text.append(f"{other} other scoped open in Decisions Register.")
    elif decisions_enabled:
        decisions_text.append("⚠️ Decisions register unavailable.")
    else:
        decisions_text.append("Decisions register disabled.")
    if not action_text:
        action_text.append("See drift evidence and local state for takeaways." if drift_takeaways else "No actions to display.")
    project_number = config.github["project_number"]
    board = board_text(state, pending, project_number)
    thread_bits = [f"{packed.retained_counts['drift']} drift findings with evidence" if packed.retained_counts["drift"] else "",
                   "PR breakdown" if packed.retained_counts["unmapped_owners"] else ""]
    if packed.retained_counts:
        board += " · Thread: " + (", ".join(filter(None, thread_bits)) or "additional details") + " ↓"
    links = [project_link(config.github["org"], project_number),
             hygiene_link(config.pr_hygiene["dashboard_url"])]
    origin = config.decisions.get("base_url", DECISIONS_ORIGIN)
    if decisions_enabled and origin in trusted_origins(os.environ):
        links.append(TrustedLink(origin, "Decisions Register"))
    warn = (degradation or decisions_warning(state) or (model.drift and model.drift[1])
            or any(epic.get("overdue") or epic.get("derived_health") == "Blocked"
                   for epic in state["epics"] if status_category(config, epic) != "ignored"))
    title = f"{'⚠️ ' if warn else ''}{config.display_name} · v{state['active_release']} Roadmap"
    blocks = [{"type": "fields", "fields": kpis}, {"type": "divider"}]
    for label, lines in (("Needs Attention", attention_text), ("Open Blocking Decisions", decisions_text),
                         ("What to Tackle Next", action_text)):
        blocks.append({"type": "text", "text": "\n".join([bold(label, target), *lines])})
    blocks.extend([{"type": "divider"}, {"type": "text", "text": board, "muted": True},
                   {"type": "links", "links": [{"url": link.url, "label": link.label} for link in links]}])
    return {"title": plain(title, target="plain"), "subtitle": plain(" · ".join(subtitle_parts), target=target),
            "blocks": blocks}, packed


def render_orca_card(model):
    card, packed = build_card(model, "markdown")
    validate_orca_card(card)
    return card, packed


def render_slack_blocks(model):
    card, packed = build_card(model, "slack")
    validate_orca_card(card)

    def mrkdwn(value):
        return {"type": "mrkdwn", "text": value, "verbatim": True}

    blocks = [{"type": "header", "text": {"type": "plain_text", "text": card["title"]}},
              {"type": "context", "elements": [mrkdwn(card["subtitle"])]}]
    for block in card["blocks"]:
        match block["type"]:
            case "divider":
                blocks.append(block)
            case "text":
                blocks.append({"type": "section", "text": mrkdwn(block["text"])})
            case "fields":
                blocks.append({"type": "section", "fields": [
                    mrkdwn(f"*{html.escape(pair['label'], quote=False)}*\n{pair['value']}") for pair in block["fields"]]})
            case "links":
                links = " · ".join(TrustedLink(pair["url"], pair["label"]).render("slack") for pair in block["links"])
                blocks.append({"type": "section", "text": mrkdwn(links)})
    payload = {"text": html.escape(card["title"], quote=False) + "\n" + card["subtitle"], "blocks": blocks, "parse": "none",
               "link_names": False, "unfurl_links": False, "unfurl_media": False}
    return payload, packed


# The preview formats only the inline syntax emitted by the digest.
PREVIEW_INLINE = re.compile(
    r"\\(.)|\[((?:\\.|[^\]\\])*)\]\((https://[^()\s]+)\)|`([^`]+)`|\*\*([^*\n]+)\*\*"
)
PREVIEW_CSS = """
:root{color-scheme:light dark;font:15px/1.5 system-ui,sans-serif;background:#edf0f4;color:#212432}
body{max-width:820px;margin:2rem auto;padding:0 1rem}small,.muted,.subtitle{color:#4f596c}
article,aside,details{background:#fff;border:1px solid #dce1eb;border-radius:12px;padding:1.15rem;margin:.9rem 0}
aside{margin-left:2rem;border-left:4px solid #794b8c}h1{font-size:1.3rem;margin:0}h2{font-size:1.05rem;margin:0}
p{margin:.65rem 0}.copy{white-space:pre-wrap;overflow-wrap:anywhere}dl{display:grid;grid-template-columns:repeat(2,1fr);gap:.6rem}
dl div{background:#f0f3fa;border-radius:6px;padding:.5rem .65rem}dt{font-weight:650}dd{margin:0}
a{color:#2159a5}nav{display:flex;gap:.5rem;flex-wrap:wrap}nav a{border:1px solid #dde2ef;border-radius:6px;padding:.3rem .6rem}
code{font-size:.875em;background:#eef0f5;padding:.075rem .25rem;border-radius:4px}pre{overflow:auto}
hr{border:0;border-top:1px solid #dce1eb}
@media(prefers-color-scheme:dark){:root{background:#14151a;color:#e8e8ef}article,aside,details{background:#20222b;border-color:#44485a}
small,.muted,.subtitle{color:#bac5db}dl div,code{background:#32374a}a{color:#accaff}hr{border-color:#44485a}}
"""


def preview_inline(value):
    result, end = [], 0
    for match in PREVIEW_INLINE.finditer(value):
        result.append(html.escape(value[end:match.start()], quote=True))
        if match[1] is not None:
            result.append(html.escape(match[1], quote=True))
        elif match[2] is not None:
            result.append(f'<a href="{html.escape(match[3], quote=True)}">{preview_inline(match[2])}</a>')
        elif match[4] is not None:
            result.append(f"<code>{html.escape(match[4], quote=True)}</code>")
        else:
            result.append(f"<strong>{html.escape(match[5], quote=True)}</strong>")
        end = match.end()
    result.append(html.escape(value[end:], quote=True))
    return "".join(result)


def render_preview_html(card, evidence):
    estimate = validate_orca_card(card)
    card_json = serialize_card(card)
    sections = []
    for block in card["blocks"]:
        match block["type"]:
            case "text":
                style = "copy muted" if block.get("muted") else "copy"
                sections.append(f'<p class="{style}">{preview_inline(block["text"])}</p>')
            case "divider":
                sections.append("<hr>")
            case "fields":
                fields = "".join(f"<div><dt>{html.escape(pair['label'], quote=True)}</dt>"
                                 f"<dd>{preview_inline(pair['value'])}</dd></div>" for pair in block["fields"])
                sections.append(f"<dl>{fields}</dl>")
            case "links":
                links = "".join(f'<a href="{html.escape(pair["url"], quote=True)}">'
                                f'{html.escape(pair["label"], quote=True)}</a>' for pair in block["links"])
                sections.append(f"<nav>{links}</nav>")
    return (
        '<!doctype html>\n<html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
        f'<title>Roadmap digest preview</title><style>{PREVIEW_CSS}</style><body>'
        '<small>Local visual approximation of Slack. The installed Orca client validates delivery separately.</small>'
        f'<p>Orca card valid · {len(card["blocks"]) + 1 + ("subtitle" in card)}/50 compiled blocks · '
        f'{estimate:,}/39,000 fallback characters · {size(card_json):,}/262,144 JSON bytes · '
        f'{size(evidence):,}/11,500 evidence bytes</p>'
        f'<article><h1>{html.escape(card["title"], quote=True)}</h1>'
        f'<p class="subtitle">{preview_inline(card.get("subtitle", ""))}</p>{"".join(sections)}</article>'
        f'<aside><h2>Evidence thread</h2><p class="copy">{preview_inline(evidence) or "No evidence reply."}</p></aside>'
        f'<details><summary>Raw card JSON</summary><pre><code>{html.escape(card_json, quote=True)}</code></pre></details>'
        f'<details><summary>Raw evidence Markdown</summary><pre><code>{html.escape(evidence, quote=True)}</code>'
        '</pre></details></body></html>\n'
    )
