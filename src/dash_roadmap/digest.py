
"""Render a deterministic Slack payload or Markdown from a local snapshot."""

import re
import unicodedata

from .config import ConfigError, https_url, pr_identity
from .pr_hygiene import timestamp

LIMIT = 3900
PROJECT = re.compile(r"https://github\.com/orgs/[A-Za-z0-9][A-Za-z0-9-]*/projects/[1-9][0-9]*")
DEFAULT_DASHBOARD = "https://pr-hygiene.services.dash.org/"
NEUTRALIZE = str.maketrans({"*": "＊", "_": "＿", "~": "～", "\x60": "｀", "\u2028": " ", "\u2029": " "})
MARKDOWN = re.compile(r"([\\[\]()#!|])")


def plain(value, *, markdown=False):
    value = "" if value is None else str(value)
    value = "".join(
        " " if char.isspace() else char
        for char in value
        if char.isspace() or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
    )
    value = " ".join(value.split()).translate(NEUTRALIZE)
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return MARKDOWN.sub(r"\\\1", value) if markdown else value


def canonical_pr_url(key):
    try:
        repo, number = pr_identity(key)
        return f"https://github.com/{repo}/pull/{number}"
    except (ConfigError, ValueError):
        return None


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
    stale = len(hygiene.get("stale_repos", []))
    expired = len(hygiene.get("expired_repos", []))
    missing = hygiene.get("missing_prs_count", 0)
    errors = len(state.get("github_read_errors", {}))
    warning = []
    if not hygiene["available"]:
        warning.append("PR Hygiene snapshot unavailable")
    if hygiene.get("mixed_snapshots"):
        warning.append("mixed snapshot timestamps")
    if stale or expired:
        warning.append(f"{stale} stale and {expired} expired repositories")
    if type(missing) is int and missing:
        warning.append(f"{missing} GitHub PRs missing from PR Hygiene")
    if errors:
        warning.append(f"{errors} incomplete GitHub reads")
    if any(not epic["hygiene_complete"] for epic in state["epics"]) and not warning:
        warning.append("incomplete PR Hygiene")
    if warning:
        return "Warning: " + ", ".join(warning) + ". Dependent actions and summaries are suppressed."
    return f"PR Hygiene as of {generated}" if generated else "Warning: PR Hygiene timestamp unavailable."


def body_lines(state, markdown):
    def safe(value):
        return plain(value, markdown=markdown)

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
    if state["unmapped_prs"]:
        yield f"{bold}Unmapped PRs ({len(state['unmapped_prs'])}){bold}", True
        for pr in state["unmapped_prs"]:
            url = canonical_pr_url(pr["key"])
            label = safe(pr["key"])
            reference = link(url, label, markdown) if url else label
            yield f"• {reference} · {safe(pr['title'])} · {safe(pr['stage'] or 'unknown')}", False


def size(text):
    return len(text.encode("utf-8"))


def render(state, format_="slack", *, dashboard_url=DEFAULT_DASHBOARD):
    if format_ not in {"slack", "markdown", "json"}:
        raise ValueError("Unknown digest format")
    markdown = format_ == "markdown"
    if not PROJECT.fullmatch(state["project_url"]):
        raise ValueError("Invalid canonical GitHub Project URL")
    https_url(dashboard_url)
    if state["pr_hygiene"].get("dashboard_url", dashboard_url) != dashboard_url:
        raise ValueError("Snapshot PR Hygiene dashboard does not match the configured URL")
    bold = "**" if markdown else "*"
    release = plain(str(state["active_release"])[:80], markdown=markdown)
    team = plain(str(state["team"])[:32], markdown=markdown)
    header = f"{bold}{team} roadmap · {release}{bold}\n{plain(freshness(state), markdown=markdown)}"
    footer = " · ".join((link(state["project_url"], "Roadmap Project", markdown),
                         link(dashboard_url, "PR Hygiene dashboard", markdown)))
    budget = LIMIT - 1 - size(header) - size(footer) - size("\n\n\n\n")
    if budget < 0:
        raise ValueError("Digest header and footer exceed the message budget")
    selected, omitted = [], 0
    lines = body_lines(state, markdown)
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
