
"""Render a deterministic Slack payload or Markdown from a local snapshot."""

import re
import unicodedata

from .config import ConfigError, https_url, pr_identity
from .pr_hygiene import hygiene_degradation_reasons, timestamp

LIMIT = 3900
PROJECT = re.compile(r"https://github\.com/orgs/[A-Za-z0-9][A-Za-z0-9-]*/projects/[1-9][0-9]*")
DEFAULT_DASHBOARD = "https://pr-hygiene.services.dash.org/"
NEUTRALIZE = str.maketrans({"*": "＊", "_": "＿", "~": "～", "\x60": "｀", "\u2028": " ", "\u2029": " "})
# Brackets and pipes are what could form a link, image, or table cell; `NEUTRALIZE` and the HTML
# entities above already defuse emphasis, code, and angle-bracket markup, so other punctuation stays readable.
MARKDOWN = re.compile(r"([\\[\]|])")
DRIFT_LABELS = {"on_plan": "On plan", "slipping": "Slipping", "blocked": "Blocked", "off_plan": "Off plan",
                "scope_shift": "Scope shift"}
DRIFT_SUMMARY = 160
DRIFT_QUOTE = 120
DRIFT_EVIDENCE = 2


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
    release = plain(str(state["active_release"])[:80], markdown=markdown)
    team = plain(str(state["team"])[:32], markdown=markdown)
    header = f"{bold}{team} roadmap · {release}{bold}\n{plain(freshness(state), markdown=markdown)}"
    findings, drift_warnings = (drift[0], drift[1]) if drift else ((), ())
    if drift_warnings:
        header += "\n" + plain("Drift warning: " + "; ".join(drift_warnings) + ".", markdown=markdown)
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
