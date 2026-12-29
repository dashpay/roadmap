"""Build the native roadmap card from an effective release graph."""

import html
import json
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date

from . import actions, signals
from .config import DECISIONS_ORIGIN, LOGIN, ConfigError, pr_identity
from .digest import (
    DEFAULT_DASHBOARD,
    Prose,
    Row,
    TrustedLink,
    hygiene_link,
    issue_link,
    mrkdwn,
    native_message,
    plain,
    pr_link,
    register_link,
    register_page,
    slack_context,
    slack_disclosure,
    slack_section,
    transcript_link,
)
from .drive_transcripts import SHA256
from .graph import available, unread_projection, valid_time
from .pr_hygiene import isoformat
from .qa import qa_line
from .slack_blocks import InvalidBlocks, validate_message

TABLE_COLUMNS = 4
DO_FIRST = 5
PARENT_ACTIONS = 15
DASH = "—"
HOLDS = ("decisions", "questions", "expectations")
REGISTER_MAP = dict(zip("RDQE", ("epics", *HOLDS), strict=True))
TARGET_MAP = {"decide": "decisions", "answer": "questions", "deliver": "expectations",
              "close-out": "epics", "review": "prs", "author-fix": "prs", "land": "prs", "re-date": "gates"}
VERBS = {"decide": "Decide", "review": "Review", "land": "Merge", "author-fix": "Address the review of",
         "answer": "Answer", "deliver": "Deliver", "close-out": "Close", "stale": "Close or revive",
         "re-date": "Set a date for the", "unblock-review": "Name a second approver for",
         "track": "Link", "hygiene": "Check PR Hygiene", "follow-up": "Confirm the status of"}
VERDICT_LABEL = {"off_track": ("🔴", "Off track"), "at_risk": ("🟡", "At risk"),
                 "on_track": ("🟢", "On track"), "unknown": ("⚪", "Unknown")}
PR_STAGE = {"ready-for-human": "review", "waiting-bots": "waiting for bots",
            "waiting-author": "waits on its author", "waiting-self-review": "self-review",
            "ready-to-merge": "ready to merge", "draft": "draft"}
# The final label has 2–24 Unicode word characters excluding digits and underscores.
# A trailing underscore or hyphen can be punctuation after a domain.
DOMAIN_RUN = re.compile(r"(?:[^\W_][\w-]*\.)+[^\W\d_]{2,24}(?![^\W_])")
LINK_TOKEN = re.compile(r"<([^<>\s|]+)\|([^<>]+)>")
LINEBREAKS = frozenset("\t\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
NODE_MARKER = "\x00"


def normalize(value):
    value = "" if value is None else str(value)
    return " ".join("".join(
        " " if c in LINEBREAKS else c
        for c in value if c in LINEBREAKS or unicodedata.category(c) not in {"Cc", "Cf", "Cs"}
    ).split())


def safe_text(value, target, limit=None):
    value = normalize(value)
    if limit is not None and len(value) > limit:
        value = value[:limit].rstrip() + "…"

    return plain(DOMAIN_RUN.sub(lambda match: match[0].replace(".", "․"), value), target=target)


def fit(value, visible, raw, target="slack"):
    return Row((SafeProse(value, visible=visible),)).bounded(target, raw, len) or ""


@dataclass(frozen=True)
class SafeProse(Prose):
    visible: int | None = None

    def render(self, target, limit):
        if self.visible is not None:
            limit = self.visible if limit is None else min(limit, self.visible)
        return safe_text(self.value, target, limit)


@dataclass(frozen=True)
class SignalProse(Prose):
    signal: signals.Signal | None = None
    field: str = "action"
    visible: int = 160
    node: str | TrustedLink = ""

    def render(self, target, limit):
        limit = self.visible if limit is None else min(limit, self.visible)
        if self.field != "action":
            return safe_text(self.signal.explanation(self.field, limit), target)
        sentence, topic = self.signal.wording(NODE_MARKER, limit)
        node = self.node.render(target) if isinstance(self.node, TrustedLink) else self.node
        if NODE_MARKER in sentence:
            head, tail = sentence.split(NODE_MARKER)
            return safe_text(head, target) + " " + node + " " + safe_text(tail, target)
        label = node or safe_text(topic, target)
        return safe_text(sentence, target) + (f" · {label}" if label else "")


class OwnerPlan:
    """Assign collapsed-view references before formatting any row."""

    def __init__(self):
        self.owners = {}

    def claim(self, ref, owner):
        self.owners.setdefault(ref, owner)

    def reference(self, ref, owner):
        if ref not in self.owners:
            raise ValueError("Unplanned card reference")
        return self.owners[ref] == owner


def plural(count, word, many=None):
    return f"{count} {word if count == 1 else many or word + 's'}"


def short_date(value):
    return date.fromisoformat(value[:10]).strftime("%b %-d") if value else ""


def age(hours):
    if hours is None:
        return ""
    return "under 1 h" if hours < 1 else f"{hours} h" if hours < 48 else f"{hours // 24} d"


def login(value):
    return value if isinstance(value, str) and LOGIN.fullmatch(value) else ""


def actor_text(actors, target):
    names = [safe_text(name, target) for a in actors if (name := login(a))]
    if target == "slack":
        names = [f"*{name}*" for name in names]
    if len(names) > 2:
        return f"{names[0]}, {names[1]} or {len(names)-2} others"
    return " or ".join(names)


@dataclass
class LinkGroup:
    parts: list
    lead: str = ""
    separator: str = ", "
    omitted: int = 0

    def drop(self):
        self.parts.pop()
        self.omitted += 1

    def pieces(self):
        if not self.parts and not self.omitted:
            return ()
        parts = [self.lead]
        for index, part in enumerate(self.parts):
            if index:
                parts.append(self.separator)
            parts.append(part)
        if self.omitted:
            parts.extend((self.separator if self.parts else "", f"+{self.omitted} more"))
        return tuple(parts)


@dataclass(frozen=True)
class Entry:
    block: dict
    coordinate: str = ""
    title: str = ""
    evidence: tuple = ()


def message_entry(value, **kwargs):
    return Entry(slack_section(value), **kwargs)


class Card:
    def __init__(self, graph, config, now, signal_set, active_files, qa=None):
        if graph["error"]:
            graph = unread_projection(graph, "unavailable")
        self.graph = graph
        self.coverage = graph["coverage"]
        self.config = config
        self.now = now
        self.release = graph["release"]["id"]
        self.qa = qa
        self.origin = config.decisions.get("base_url", DECISIONS_ORIGIN)
        self.dashboard = config.pr_hygiene.get("dashboard_url", DEFAULT_DASHBOARD)
        self.primary = config.github["primary_repo"]
        self.gates = [g for g in graph["gates"].values() if g["active"] and g["blocking"]]
        self.review = available("review", self.coverage)
        self.files = active_files or {}
        self.unread = bool(graph["error"] or graph["hygiene"]["code"] == "snapshot_old")
        self.signals = {s.id: s for s in signal_set.signals} if signal_set and not self.unread else {}
        self.warnings = signal_set.warnings if signal_set else ()
        self.prebatch = actions.prebatch(graph)
        self.attachment = signals.attacher(graph, self.prebatch, self.signals.values())
        self.ranked = actions.rank(graph, attach=self.attachment)
        self.verdict = actions.verdict(graph, self.ranked)
        self.urls = set()
        self.owners = OwnerPlan()
        self.epics = [e for e in graph["epics"].values() if e["committed"]]
        self.open_epics = sorted((e for e in self.epics if e["status"] in {"open", "unverified"}),
                                 key=self.epic_order)
        self.missing = len({identifier for gate in self.gates for identifier in gate["missing_epics"]})
        self.plan_actions()

    def bounded_link(self, link, compact, label=None):
        if link:
            label = safe_text(link.label if label is None else label, "plain").replace("|", "｜")
            result = TrustedLink(link.url, label)
            if len(result.render("slack")) <= 300:
                self.urls.add(result.url)
                return result
        return safe_text(compact, "slack")

    def node_ref(self, key, preferred=None):
        if preferred:
            return preferred, key
        if key.startswith("gate:"):
            return "gates", key[5:]
        if key[:1] in REGISTER_MAP and re.fullmatch(r"[RDQE]-[0-9]+", key):
            return REGISTER_MAP[key[0]], key
        return ("prs" if key in self.graph["prs"] else "issues"), key

    def node_link(self, ref, rank=None, *, target_ref=False):
        if rank and rank <= DO_FIRST and not self.owners.reference(ref, rank):
            owner = self.owners.owners[ref]
            return f"see action {owner}" if target_ref else None
        name, key = ref
        if name == "gates":
            return fit(self.graph[name][key]["label"] + " gate", 60, 150)
        if name in ("prs", "issues"):
            try:
                repo, number = pr_identity(key)
            except (ConfigError, ValueError):
                return fit(key, 50, 100)
            if name == "issues":
                return self.bounded_link(issue_link(repo, number), f"Issue #{number}")
            label = f"#{number}" if repo == self.primary else f"{repo.split('/')[-1]}#{number}"
            return self.bounded_link(pr_link(repo, number), f"PR #{number}", label)
        return self.bounded_link(register_link(self.origin, key), key)

    def action_target(self, action):
        if action.kind == "follow-up":
            return self.node_ref(action.refs[0]) if action.refs else None
        if action.inferred and action.kind == "track":
            return self.node_ref(action.refs[0], "prs")
        if action.members or action.kind not in TARGET_MAP:
            return None
        return self.node_ref(action.target.removeprefix("gate:") if action.kind == "re-date" else action.target,
                             TARGET_MAP[action.kind])

    def action_refs(self, action):
        preferred = "prs" if action.kind in ("decide", "track", "unblock-review", "stale", "hygiene") else None
        for row in action.members:
            if target := self.action_target(row):
                yield target
            yield from self.action_refs(row)
        yield from (self.node_ref(key, preferred) for key in action.refs)

    def plan_actions(self):
        for rank, action in enumerate(self.ranked[:DO_FIRST], 1):
            if target := self.action_target(action):
                self.owners.claim(target, rank)
        for rank, action in enumerate(self.ranked[:DO_FIRST], 1):
            for ref in self.action_refs(action):
                self.owners.claim(ref, rank)

    def node_title(self, ref):
        if ref is None:
            return ""
        name, key = ref
        node = self.graph[name].get(key, {})
        return node.get("title") or node.get("question") or node.get("what") or node.get("label") or key

    def meeting_link(self, evidence):
        fact = evidence.proofs[0]
        label = short_date(fact.meeting) + " standup"
        return self.bounded_link(transcript_link({"transcript_file_id": fact.file_id}, self.files), label, label)

    def action_entry(self, rank, action):
        target = self.action_target(action)
        title = self.node_title(target) or VERBS[action.kind]
        if target and target[0] == "gates":
            title += " gate"
        return message_entry(self.action_line(rank, action), coordinate=f"action {rank}", title=title,
                             evidence=tuple(self.signals[key] for key in action.signals))

    def action_line(self, rank, action, target="slack", *, prefix=True, maximum=None):
        limit = maximum if maximum is not None else 560 if rank <= DO_FIRST else 900
        link_limit = 3 if rank <= DO_FIRST else 8
        primary = self.action_target(action)
        item = self.node_link(primary, rank, target_ref=True) if primary else ""
        evidence = self.signals[action.signals[0]] if action.signals else None
        meeting = self.meeting_link(evidence) if evidence else ""
        who = actor_text(action.actors, target)
        start = (f"{rank}. " if prefix else "") + (f"{who} · " if who else "")
        facts = dict(action.facts)
        epic = self.graph["epics"].get(action.epic)
        epic_text = (" · ", SafeProse(epic["title"], visible=40)) if epic else ()
        waiting = age(action.age_hours)
        title = SafeProse(self.node_title(primary), visible=90)
        day = actions.action_day(action, self.graph["action_days"]) if rank <= DO_FIRST else None
        new = action.kind == "decide" and action.target in self.graph["delta"]["opened"]
        suffix = []
        groups = []

        def group(refs, lead=": "):
            refs = list(dict.fromkeys(refs))
            links = [link for ref in refs if (link := self.node_link(ref, rank)) is not None]
            result = LinkGroup(links, lead, omitted=len(refs)-len(links))
            groups.append(result)
            return result

        verb = VERBS[action.kind]
        if action.kind == "author-fix" and facts.get("engine_state") == "waiting-self-review":
            verb = "Finish the self-review of"
        match action.kind:
            case _ if action.members:
                body = self.batch_parts(action, verb, epic, group)
                epic_text = ()
            case "decide":
                body = [f"{verb} ", item, " · ", title]
                frees = facts.get("frees_prs", 0)
                if facts.get("last_item"):
                    body.append(" — last open item of this epic")
                if frees:
                    freed = [self.node_ref(k, "prs") for k in action.refs
                             if self.graph["prs"].get(k, {}).get("open") is True]
                    part = group(freed, "") if len(freed) == 1 else None
                    body.extend((" · frees " if facts.get("last_item") else " — frees ", ("free", part, frees)))
                if facts.get("irreversible"):
                    suffix.append((" · cannot be undone",))
            case "review" | "author-fix" | "land":
                body = [f"{verb} ", item, " · ", title]
                if waiting and action.kind != "land":
                    body.append(f" — waiting {waiting}")
            case "re-date":
                gate = self.graph["gates"][primary[1]]
                dated = gate["state"] == "overdue"
                body = ["Set a new date for the " if dated else "Set a date for the ", item,
                        f" — {plural(len(action.refs), 'epic')} open"]
                if dated:
                    body.append(f" · {-gate['days']} d late")
            case "unblock-review":
                area = fit(facts.get("area"), 40, 120, target) or "review"
                body = [f"Name a second {area} approver — {login(facts.get('approver'))} is the only approver on "
                        f"{plural(len(action.refs), 'PR')} waiting for review", group(self.action_refs(action))]
            case "track" if action.inferred:
                body = ["Link ", item, f" by {login(facts.get('author'))} to an epic · standup"]
            case "track":
                body = [f"Link {plural(len(action.refs), 'PR')} by {login(facts.get('author'))} to an epic",
                        group(self.action_refs(action))]
            case "close-out":
                body = ["Close ", item, " ", title,
                        " — nothing is open" if facts.get("status") == "ready" else " — it has no items"]
                epic_text = ()
            case "stale":
                body = [f"Close or revive {plural(len(action.refs), 'PR')} idle for over 14 days",
                        group(self.action_refs(action))]
            case "hygiene":
                body = [f"{plural(facts.get('count', len(action.refs)), 'late PR')} on the release branch "
                        f"are outside the {safe_text(self.release, target)} epics"]
                if author := login(facts.get("busiest_author")):
                    body.append(f" — most wait on {author} ({facts['busiest_count']})")
                body.extend((" · ", self.bounded_link(hygiene_link(self.dashboard), "PR Hygiene")))
            case "answer":
                body = ["Answer ", item, " · ", title]
                if waiting:
                    body.append(f" — asked {waiting} ago")
            case "deliver":
                expectation = self.graph["expectations"][action.target]
                late = facts.get("days_late", 0)
                body = ["Deliver ", item, " · ", title,
                        f" — {late} d late" if late else f" — due {short_date(expectation['due'])}"]
            case "follow-up":
                body = [SignalProse(evidence.finding["recommended_action"] + evidence.finding.get("topic", ""),
                                    signal=evidence, node=item), " · standup"]
                epic_text = ()
            case _:
                raise ValueError("Unsupported card action")

        reason = ()
        if action.reason and action.kind != "follow-up" and evidence and evidence.explanation("reason", 120):
            has_dash = any(isinstance(part, str) and " — " in part or isinstance(part, tuple) for part in body)
            reason = (" · " if has_dash else " — ", SignalProse(evidence.finding.get("reason", ""),
                                                               signal=evidence, field="reason", visible=120))
        optional = {"day": (f" · day {day}",) if day else (), "new": (" · new",) if new else (),
                    "epic": epic_text, "reason": reason}
        fixed_links = sum(isinstance(part, TrustedLink) for part in (item, meeting))
        if action.kind == "hygiene":
            fixed_links += isinstance(body[-1], TrustedLink)

        def drop_link():
            for part in reversed(groups):
                if part.parts:
                    part.drop()
                    return True
            return False

        while fixed_links + sum(isinstance(p, TrustedLink) for g in groups for p in g.parts) > link_limit:
            if not drop_link():
                break

        def row():
            parts = [start]
            for part in body:
                if isinstance(part, LinkGroup):
                    parts.extend(part.pieces())
                elif isinstance(part, tuple):
                    _, free, count = part
                    parts.extend(free.parts if free and free.parts else (plural(count, "PR"),))
                else:
                    parts.append(part)
            parts.extend(optional["epic"])
            for clause in suffix:
                parts.extend(clause)
            parts.extend(optional["new"])
            parts.extend(optional["reason"])
            if meeting:
                parts.extend((" · ", meeting))
            parts.extend(optional["day"])
            return Row(tuple(parts))

        while len(row().render(target)) > limit and drop_link():
            pass
        if len(row().render(target)) > limit and isinstance(meeting, TrustedLink):
            meeting = meeting.render("plain")
        for field in optional:
            if len(row().render(target)) <= limit:
                break
            optional[field] = ()
        if result := row().bounded(target, limit, len):
            return result
        if action.kind == "follow-up":
            compact = SignalProse(evidence.finding["recommended_action"], signal=evidence,
                                  node=self.compact(primary) if primary else "", visible=30)
            return Row((start, compact)).bounded(target, limit, len)
        return f"{start}{verb} {self.compact(primary) if primary else ''}".rstrip()

    @staticmethod
    def compact(ref):
        name, key = ref
        if name in ("prs", "issues"):
            kind = "PR" if name == "prs" else "issue"
            return f"{kind} #{key.rsplit('#', 1)[1]}"
        return safe_text(key, "plain", 60)

    def batch_parts(self, action, verb, epic, group):
        members = action.members
        if action.kind == "decide":
            label = SafeProse(epic["title"], visible=40) if epic else f"other {safe_text(self.release, 'slack')} epics"
            agree = [member for member in members if dict(member.facts).get("picks_agree")]
            other = [member for member in members if member not in agree]
            body = [f"{len(members)} decisions in the way of ", label]
            if agree:
                body.append(group(map(self.action_target, agree), " — author and grader agree on "))
            if other:
                body.append(group(map(self.action_target, other), "; also " if agree else ": "))
            return body
        if action.kind == "track":
            authors = Counter()
            for member in members:
                if name := login(dict(member.facts).get("author")):
                    authors[name] += len(member.refs)
            return ["Link untracked PRs to epics — ",
                    SafeProse(", ".join(f"{name} ({count})" for name, count in sorted(authors.items())), visible=120)]
        if action.kind == "author-fix":
            stages = {dict(member.facts).get("engine_state") for member in members}
            if stages == {"waiting-self-review"}:
                verb = "Finish the self-review of"
            elif stages != {"waiting-author"}:
                verb = "Follow up on"
        noun = {"close-out": "epic", "review": "PR", "author-fix": "PR", "land": "PR",
                "answer": "question", "deliver": "expectation"}[action.kind]
        return [f"{verb} {plural(len(members), noun)}", group(map(self.action_target, members))]

    def late_reviews(self, epic):
        if not self.review:
            return []
        return [key for key in epic["open"]["prs"]
                if (h := self.graph["prs"].get(key, {}).get("hygiene")) and
                h["engine_state"] == "ready-for-human" and h["lateness"] in actions.LATE]

    def holds(self, epic):
        return [(name, key) for name in HOLDS for key in sorted(epic["open"][name], key=record_number)]

    def epic_order(self, epic):
        return (not epic["overdue"], epic["due"] or "9999-12-31",
                -(len(self.holds(epic)) + epic["hidden_holds"] + len(self.late_reviews(epic))),
                -sum(len(epic["open"][name]) for name in ("prs", "issues")), record_number(epic["id"]))

    def gate_clause(self, gate, target, label_limit):
        label = fit(gate["label"], label_limit, 75, target)
        day = short_date(gate["target_date"])
        days = gate["days"]
        clauses = {
            "overdue": lambda: f"is {plural(-days, 'day')} past {day}",
            "upcoming": lambda: f"is {day}, {plural(days, 'day')} left" if days >= 0 else f"is {day}",
            "due_today": lambda: "is due today",
            "deferred": lambda: f"date {day} passed, open epics agreed for {short_date(gate['until'])}",
            "uncertain": lambda: f"date {day} passed, agreed new dates could not be read",
            "undated": lambda: "has no date",
            "closed": lambda: "is closed",
            "missing": lambda: "cannot be confirmed closed",
            "no_scope": lambda: "has no epics assigned",
            "unread": lambda: f"is {day}" if day else "has no date",
        }
        return f"{label} gate {clauses[gate['state']]()}"

    def source_reasons(self):
        reasons = []
        limit = self.graph["limits"]["max_age_hours"]
        for source, code in self.verdict.reasons:
            if source == "graph":
                return ["the roadmap graph could not be built"]
            if source == "snapshot":
                hours = elapsed_hours(self.now, self.graph["generated_at"])
                return [f"this snapshot is {hours} h old, limit {limit} h"]
            if source in ("roadmap", "decisions"):
                label = ("Decisions Register is not connected" if code in {"register_unconfigured", "register_disabled"}
                         else "Decisions Register could not be read")
            elif source == "hygiene":
                stamp = self.graph["hygiene"]["oldest_at"] or self.graph["hygiene"]["generated_at"]
                hours = elapsed_hours(self.now, stamp)
                label = (f"PR Hygiene data is {hours} h old, limit {limit} h" if code == "expired"
                         else "PR Hygiene data is incomplete")
            else:
                label = "GitHub data is incomplete"
            if label not in reasons:
                reasons.append(label)
        return reasons

    def verdict_line(self, target, label_limit=20):
        emoji, label = VERDICT_LABEL[self.verdict.code]
        verdict = f"{emoji} *{label}*" if target == "slack" else f"{emoji} {label}"
        return " · ".join([verdict, *self.source_reasons(),
                           *(self.gate_clause(g, target, label_limit) for g in self.gates)])

    def head(self):
        date_label = short_date(self.graph["today"])
        team = fit(self.config.display_name, 55, 95)
        release = fit(self.release, 25, 45)
        scale = []
        if self.coverage["roadmap"]:
            opened = {name: {key for epic in self.epics for key in epic["open"][name]}
                      for name in ("prs", "issues", *HOLDS)}
            work = sum(sum(self.graph[name].get(key, {}).get("open") is True for key in opened[name])
                       for name in ("prs", "issues"))
            if work:
                scale.append(f"{plural(work, 'open item')} in {plural(len(self.epics), 'epic')}")
            late = {key for epic in self.epics for key in self.late_reviews(epic)}
            counts = [plural(len(opened[name]), label) for name, label in
                      zip(HOLDS, ("decision", "question", "expectation"), strict=True) if opened[name]]
            if late:
                counts.append(plural(len(late), "late review"))
            if counts:
                scale.append(f"{natural_list(counts)} in the way")
        title = f"*{team} · {release} · {date_label}*"
        scale_line = "\n" + " · ".join(scale) if scale else ""
        settings = self.config.releases.get(self.release, {}).get("qa")
        results = "\n" + qa_line(self.qa, self.release, settings["max_age_hours"], self.now) if settings else ""
        # QA is informational: a heading too long to hold it is shown without it.
        for extra in dict.fromkeys((results, "")):
            for limit in range(20, -1, -1):
                heading = f"{title}\n{self.verdict_line('slack', limit)}{scale_line}{extra}"
                if len(heading) <= 600:
                    return slack_section(heading)
        raise InvalidBlocks("Card heading does not fit")

    def table_holds(self, epic, keys):
        holds = self.holds(epic)
        reviews = [("prs", key) for key in self.late_reviews(epic)]
        owners = self.owners.owners
        nums = sorted({owner for ref in holds + reviews if isinstance((owner := owners.get(ref)), int)})
        pieces = [f"{'actions' if len(nums) > 1 else 'action'} {', '.join(map(str, nums))}"] if nums else []
        unnamed = [ref for ref in holds if ref not in owners][:2]
        for ref in unnamed:
            self.owners.claim(ref, keys)
            if self.owners.reference(ref, keys):
                pieces.append(ref[1])
        remaining = sum(not isinstance(owners.get(ref), int) and ref not in unnamed for ref in holds)
        if remaining:
            pieces.append(plural(remaining, "more hold"))
        if count := sum(ref not in owners for ref in reviews):
            pieces.append(plural(count, "late review"))
        if count := epic["hidden_holds"]:
            pieces.append(f"{plural(count, 'hold')} not visible")
        if epic["status"] == "unverified":
            pieces.append("not fully read")
        return " · ".join(pieces) or DASH

    def table(self, where_below):
        rows = [(f"{safe_text(self.release, 'plain', 25)} epic", "Gate", "Open work", "Held up by")]
        if not self.coverage["roadmap"]:
            last = self.graph["register"]["last_ok_at"]
            label = f"Roadmap unavailable since {fresh_stamp(last)}" if last else "Roadmap has not been read yet"
            rows.append((label, DASH, DASH, DASH))
        elif not self.epics:
            if self.missing:
                label = f"{plural(self.missing, 'configured epic')} {'is' if self.missing == 1 else 'are'} not in the register"
            elif self.gates and all(g["state"] == "closed" for g in self.gates):
                label = f"All {self.release} epics are closed"
            else:
                label = f"No epics are assigned to the {self.release} gates"
            rows.append((label, DASH, DASH, DASH))
        else:
            ready = len(self.epics) - len(self.open_epics)
            cap = 9 - bool(ready)
            overflow = len(self.open_epics) > cap
            for epic in self.open_epics[:cap - overflow]:
                count = [plural(len(epic["open"][n]), word)
                         for n, word in (("prs", "PR"), ("issues", "issue")) if epic["open"][n]]
                work = " · ".join(count) if count and epic["status"] != "unverified" else DASH
                gate = self.graph["gates"].get(epic["gate"], {})
                title = safe_text(epic["title"], "plain", 60) or epic["id"]
                label = safe_text(gate.get("label"), "plain", 40) or DASH
                rows.append((title, label, work, self.table_holds(epic, ("table", epic["id"]))))
            if overflow:
                rows.append((plural(len(self.open_epics)-cap+1, "more epic"), DASH, DASH,
                             "See below" if where_below else "See thread"))
            if ready:
                rows.append((f"{plural(ready, 'epic')} with nothing open", DASH, DASH, "Close them or add items"))
        if TABLE_COLUMNS == 3:
            rows = [(title + (f" · {gate}" if i and gate != DASH else ""), work, holds)
                    for i, (title, gate, work, holds) in enumerate(rows)]
        return {"type": "table", "rows": [[{"type": "raw_text", "text": safe_text(cell, "plain")}
                                            for cell in row] for row in rows]}

    def epic_entry(self, epic, notes):
        graph = self.graph
        identifier = epic["id"]
        anchor = epic["anchor"]
        header = [self.node_link(("epics", identifier)), " ", SafeProse(epic["title"], visible=80)]
        if anchor:
            link = issue_link(anchor["repo"], anchor["number"])
            header.extend((" · ", self.bounded_link(link, f"Issue #{anchor['number']}")))
        if gate := graph["gates"].get(epic["gate"]):
            header.extend((" · ", SafeProse(gate["label"], visible=40)))
        prs = epic["open"]["prs"]
        pr_items = []
        for key in prs[:5]:
            pr = graph["prs"].get(key, {})
            stage = ""
            if self.review and (h := pr.get("hygiene")):
                stage = PR_STAGE.get(h["engine_state"], "")
                if h["engine_state"] in ("ready-for-human", "waiting-author", "waiting-self-review"):
                    if waiting := age(actions.stage_age(graph["generated_at"], h["since"])):
                        stage += f", waiting {waiting}"
                if h["lateness"] in actions.LATE:
                    stage += f"{', ' if stage else ''}{h['lateness'].replace('-', ' ')}"
            pr_items.append((self.node_link(("prs", key)), stage))
        holds = self.holds(epic)
        hold_items = [self.node_link(ref) for ref in holds[:6]]
        notes = list(notes)

        def body():
            parts = [*header, "\nOpen: "]
            for index, (link, stage) in enumerate(pr_items):
                if index:
                    parts.append(" · ")
                parts.append(link)
                if stage:
                    parts.append(" " + stage)
            if len(prs) > len(pr_items):
                parts.append(f"{' · ' if pr_items else ''}+{len(prs)-len(pr_items)} more PRs")
            issues = len(epic["open"]["issues"])
            if issues:
                parts.append(f"{' · ' if prs else ''}{plural(issues, 'issue')}")
            elif not prs:
                parts.append(DASH)
            if holds:
                parts.extend(LinkGroup(hold_items, " · In the way: ", omitted=len(holds)-len(hold_items)).pieces())
            if count := epic["hidden_holds"]:
                parts.append(f" · {plural(count, 'hold')} not visible")
            if epic["status"] == "unverified":
                parts.append(" · not fully read")
            for note in notes:
                parts.extend((f"\n{short_date(note.signal.meeting_order[0])} standup: ",
                              SignalProse(note.signal.finding["summary"], signal=note.signal,
                                          field="summary", visible=120)))
            return Row(tuple(parts))

        while len(body().render("slack")) > 900 and (hold_items or pr_items):
            (hold_items or pr_items).pop()
        residual = []
        while body().bounded("slack", 900, len) is None and notes:
            residual.insert(0, notes.pop())
        text = body().bounded("slack", 900, len)
        if text is None:
            raise InvalidBlocks("Epic row does not fit")
        return [message_entry(text, coordinate="epic note", title=epic["title"],
                              evidence=tuple(n.signal for n in notes)),
                *(self.epic_note(n) for n in residual)]

    def epic_note(self, note):
        title = self.node_title(("epics", note.node))
        row = Row((SafeProse(title, visible=80), f" · {short_date(note.signal.meeting_order[0])} standup: ",
                   SignalProse(note.signal.finding["summary"], signal=note.signal, field="summary", visible=120)))
        return message_entry(row.bounded("slack", 900, len), coordinate="epic note", title=title,
                             evidence=(note.signal,))

    def delta_entries(self):
        delta = self.graph["delta"]
        if not delta["baseline_at"]:
            return []
        result = []
        if delta["opened"] or delta["closed"]:
            groups = []
            for field, label in (("opened", "new"), ("closed", "no longer open")):
                ids = delta[field]
                groups.append(LinkGroup([self.node_link(("decisions", key)) for key in ids[:8]],
                                        f" · {label} ", omitted=max(0, len(ids)-8)))
            result.append(message_entry(pack_groups(("*Decisions*",), groups)))
        for field, label in (("merged", "Merged"), ("dropped", "Closed without merge")):
            prs = delta[field]
            if prs:
                parts = [f"*{label}*"]
                groups = []
                for key in prs[:8]:
                    ref = ("prs", key)
                    node = self.graph["prs"][key]
                    epic = self.graph["epics"].get(next(iter(node["epics"]), None))
                    groups.append(LinkGroup([self.node_link(ref)], " · "))
                    parts.extend((groups[-1], " ", SafeProse(self.node_title(ref), visible=65)))
                    if epic:
                        parts.extend((" (", SafeProse(epic["title"], visible=40), ")"))
                while True:
                    selected = sum(bool(g.parts) for g in groups)
                    # Remove whole item phrases so a compact list never shows an
                    # unattached title when its link was removed for space.
                    expanded = []
                    for p in parts:
                        expanded.extend(p.pieces() if isinstance(p, LinkGroup) else (p,))
                    if selected < len(prs):
                        expanded.append(f" · +{len(prs)-selected} more")
                    if len(Row(tuple(expanded)).render("slack")) <= 900:
                        break
                    last = max(i for i, p in enumerate(parts) if isinstance(p, LinkGroup))
                    parts = parts[:last]
                    groups.pop()
                result.append(message_entry(Row(tuple(expanded)).bounded("slack", 900, len)))
        return result

    def change_entry(self, note):
        s = note.signal
        parts = [f"*{note.kind}* · "]
        if note.kind == "Scope":
            parts.append(SignalProse(s.finding["summary"], signal=s, field="summary"))
        else:
            ref = self.node_ref(note.node)
            node = self.graph[ref[0]][ref[1]]
            done = node.get("done", 0)
            opened = sum(note.counts.values())
            total = done + opened + sum(node.get(field, 0) for field in ("dropped", "closed_other"))
            parts.extend((SafeProse(self.node_title(ref), visible=80), f": {done} of {total} done, "))
            if ref[0] == "epics":
                ids = [(name, key) for name, values in node["open"].items() for key in values]
            else:
                ids = [ref]
            parts.extend(LinkGroup([self.node_link(ref) for ref in ids[:2]], "open ",
                                   omitted=max(0, len(ids)-2)).pieces())
        parts.extend((" · ", self.meeting_link(s)))
        row = Row(tuple(parts))
        text = row.bounded("slack", 900, len)
        if text is None:
            parts[-1] = short_date(s.meeting_order[0]) + " standup"
            text = Row(tuple(parts)).bounded("slack", 900, len)
        if text is None:
            raise InvalidBlocks("Change row does not fit")
        return message_entry(text, coordinate="change", title=note.kind, evidence=(s,))

    def beyond_entries(self):
        p3 = defaultdict(list)
        for action in self.prebatch:
            if action.cls == 3 and action.kind == "decide":
                for epic in self.graph["decisions"][action.target]["epics"]:
                    p3[epic].append(action)
        result = []
        for epic in sorted((e for e in self.graph["epics"].values()
                            if e["release"] and not e["committed"] and e["status"] != "closed"),
                           key=lambda e: (e["release"], record_number(e["id"]))):
            identifier = epic["id"]
            late = []
            for key in epic["open"]["prs"] if self.review else ():
                h = self.graph["prs"].get(key, {}).get("hygiene")
                if h and h["lateness"] in actions.LATE:
                    late.append((key, h))
            if not late and not p3[identifier]:
                continue
            parts = [self.node_link(("epics", identifier)), " ", SafeProse(epic["title"], visible=80),
                     " · ", SafeProse(epic["release"], visible=25)]
            if late:
                key, h = late[0]
                parts.extend((" · ", self.node_link(("prs", key))))
                if stage := PR_STAGE.get(h["engine_state"]):
                    parts.append(f" {stage}")
                if waiting := age(actions.stage_age(self.graph["generated_at"], h["since"])):
                    parts.append(f", {waiting}")
            if p3[identifier]:
                decision = min(p3[identifier], key=lambda a: record_number(a.target))
                facts = dict(decision.facts)
                parts.extend((" · ", self.node_link(("decisions", decision.target)), f" ({facts['level']})"))
                if count := facts["frees_prs"]:
                    parts.append(f" frees {plural(count, 'PR')}")
            text = Row(tuple(parts)).bounded("slack", 900, len)
            if text is None:
                raise InvalidBlocks("Beyond row does not fit")
            result.append(message_entry(text))
        return result

    def freshness(self, quotes, meetings):
        graph = self.graph
        today = self.now.date().isoformat()
        pieces = []
        for name, stamp in (("Decisions Register", graph["register"]["fetched_at"] or graph["register"]["last_ok_at"]),
                            ("PR Hygiene", graph["hygiene"]["generated_at"])):
            if stamp:
                pieces.append(f"{name} {fresh_stamp(stamp, today)}")
        newest = signals.newest_meeting(self.files, graph["today"])
        last_meeting = signals.meeting_date(self.files[newest]) if newest else max(meetings, default=None)
        if last_meeting:
            pieces.append(f"standups through {short_date(last_meeting)}")
        if quotes:
            pieces.append(f"{plural(quotes, 'verified quote')} in thread")
        if not self.review:
            ending = ("PR Hygiene refreshes" if all(self.coverage[n] for n in ("roadmap", "decisions", "github"))
                      else "all sources are back")
            pieces.append(f"PR actions are off until {ending}")
        for name in ("questions", "expectations"):
            if not self.coverage[name]:
                pieces.append(f"{name} could not be read")
        if self.missing:
            pieces.append(f"{plural(self.missing, 'configured epic')} "
                          f"{'is' if self.missing == 1 else 'are'} not in the register")
        if self.warnings:
            pieces.append("standup notes unavailable")
        return slack_context(cap_rendered(" · ".join(pieces), 400) or "Freshness unavailable")

    def footer(self):
        links = [self.bounded_link(register_page(self.origin, name), name.title()) for name in ("roadmap", "decisions")]
        links.append(self.bounded_link(hygiene_link(self.dashboard), "PR Hygiene"))
        # Fit the group as well as each individual URL.
        for i in reversed(range(len(links))):
            if len(render_links(links)) <= 400:
                break
            if isinstance(links[i], TrustedLink):
                links[i] = links[i].render("plain")
        return slack_context(render_links(links))

    def proof_records(self, entries):
        counters = Counter()
        for entry in entries:
            if not entry.evidence:
                continue
            for item in (entry.evidence if entry.coordinate in ("epic note", "change") else (None,)):
                code = entry.coordinate
                if item is not None:
                    counters[code] += 1
                    code = f"{code} {counters[code]}"
                evidence = (item,) if item is not None else entry.evidence
                facts = {}
                for signal in evidence:
                    for fact in signal.proofs:
                        facts.setdefault((fact.file_id, fact.start, fact.end), (fact, signal))
                yield code, entry.title, list(facts.items())[:3]

    def proof(self, records):
        result, cited = [], {}
        for code, title, facts in records:
            coordinate = code.removeprefix("action ").capitalize()
            elements = [mrkdwn(f"*{coordinate} · {fit(title, 80, 400)}*")]
            for number, (key, (fact, signal)) in enumerate(facts, 1):
                if key in cited:
                    elements.append(mrkdwn(f"same as {cited[key]}"))
                    continue
                cited[key] = f"{code}, quote {number}"
                elements.append(mrkdwn(self.proof_quote(fact, signal)))
            result.append({"type": "context", "elements": elements})
        return result

    def proof_quote(self, fact, signal):
        if not SHA256.fullmatch(fact.sha256):
            raise ValueError("Invalid verified transcript digest")
        raw = next((c["speaker"] for c in signal.finding["citations"]
                    if c["type"] == "transcript" and c["transcript_file_id"] == fact.file_id
                    and c["start_char"] == fact.start and c["end_char"] == fact.end), "")
        speaker = fit(fact.speaker or raw, 60, 300)
        quote = fit(fact.quote, 160, 800)
        label = short_date(fact.meeting) + " standup"
        meeting = self.bounded_link(transcript_link({"transcript_file_id": fact.file_id}, self.files), label, label)
        meeting = meeting.render("slack") if isinstance(meeting, TrustedLink) else meeting
        suffix = " (unconfirmed)" if fact.speaker is None else ""
        return f"“{quote}” — {speaker}{suffix} · {meeting} · {chr(96)}{fact.sha256[:10]}{chr(96)}"

    def counts(self, signal_set):
        tally = Counter(action.cls for action in self.ranked)
        coverage = self.coverage
        warnings = sum(not value for value in coverage.values()) + len(self.warnings) + bool(self.missing)
        warnings += any(gate["state"] == "uncertain" for gate in self.gates) and coverage["expectations"]
        return {"team": self.config.team, "card": "v2", "status": "warning" if warnings else "ok",
                "verdict": self.verdict.code, "gates_overdue": sum(g["state"] == "overdue" for g in self.gates),
                "epics_open": len(self.epics), **{f"actions_p{i}": tally[i] for i in range(3)},
                "signals": len(self.signals) - self.attachment.unmapped,
                "signals_rejected": signal_set.rejected if signal_set and not self.unread else 0,
                "warnings_count": warnings}

    def fallback(self):
        verdict = self.verdict_line("plain")
        if not self.ranked:
            return safe_text(verdict, "plain", 299)
        first = self.action_line(1, self.ranked[0], target="plain", prefix=False)
        prefix = safe_text(verdict, "plain", max(139, 289 - len(first))) + " · First: "
        return prefix + self.action_line(1, self.ranked[0], target="plain", prefix=False,
                                         maximum=300-len(prefix))

    def build(self):
        entries = [self.action_entry(i, a) for i, a in enumerate(self.ranked, 1)]
        top = entries[:DO_FIRST]
        empty = ("Nothing needs a decision or a review right now." if all(self.coverage.values())
                 else "No action can be ranked until the sources above are back.")
        first = slack_section("*Do first*\n" + ("\n".join(e.block["text"]["text"] for e in top) if top else empty))

        notes = defaultdict(list)
        change_notes = []
        for note in self.attachment.notes:
            (notes[note.node] if note.kind == "epic" else change_notes).append(note)
        epic_groups = [self.epic_entry(epic, notes.pop(epic["id"], ())) for epic in self.open_epics]
        extra_epic_notes = [self.epic_note(note) for group in notes.values() for note in group]
        changes = self.delta_entries() + [self.change_entry(note) for note in change_notes]
        beyond = self.beyond_entries()
        outside = sum(not node["in_scope"] for node in self.graph["decisions"].values())
        register = self.bounded_link(register_page(self.origin, "decisions"), "Decisions")
        extra_beyond = [message_entry(Row((f"{plural(outside, 'open decision')} "
                                            f"{'is' if outside == 1 else 'are'} outside "
                                            f"{safe_text(self.release, 'slack', 30)} scope · ", register)).render("slack"))
                        ] if outside else []
        release = safe_text(self.release, "plain", 30)
        baseline = self.graph["delta"]["baseline_at"]
        change_title = "What changed" + (f" since {short_date(baseline)}" if baseline else "")
        titles = [f"{max(0, len(entries)-DO_FIRST)} more actions",
                  f"Where each {release} epic stands ({len(epic_groups)})",
                  f"{change_title} ({len(changes)})",
                  f"Beyond the {release} gates · {plural(len(beyond), 'epic')} at risk"]
        headings = ["Actions", "Epics", "Changes", "Beyond the gates"]
        epics = [group[0] for group in epic_groups]
        sections = [entries[DO_FIRST:PARENT_ACTIONS], epics[:10], changes[:6], beyond[:3] + extra_beyond]
        more = list(zip(headings, [entries[PARENT_ACTIONS:], epics[10:] +
                                   [entry for group in epic_groups for entry in group[1:]] + extra_epic_notes,
                                   changes[6:], beyond[3:]], strict=True))

        # Take ownership of table IDs once. Subsequent trim attempts update only
        # the pointer cell, since the table and first five rows retain their order.
        table = self.table(where_below=True)
        head, footer = self.head(), self.footer()
        while True:
            overflow = [entry for _, group in more for entry in group]
            records = list(self.proof_records([*top, *(entry for group in sections for entry in group), *overflow]))
            citations = {key: fact.meeting for _, _, citations in records for key, (fact, _) in citations}
            disclosures = [slack_disclosure(title, [e.block for e in group], "")
                           for title, group in zip(titles, sections, strict=True) if group]
            pointer = "See below" if sections[1] else "See thread"
            for row in table["rows"]:
                if row[-1]["text"] in ("See below", "See thread"):
                    row[-1]["text"] = pointer
            parent = native_message(self.fallback(), [head, first, table, *disclosures,
                                                       self.freshness(len(citations), citations.values()), footer])
            try:
                validate_message(parent, parent=True)
            except InvalidBlocks:
                for index in (3, 2, 1):
                    if sections[index]:
                        more.append((headings[index], sections[index]))
                        sections[index] = []
                        break
                else:
                    if not sections[0]:
                        raise
                    # Keep the moved actions in rank order within the trim group.
                    if more[-1][0] != "Trimmed actions":
                        more.append(("Trimmed actions", []))
                    more[-1][1].insert(0, sections[0].pop())
                continue
            break
        replies = pack_thread("Proof", [("", block) for block in self.proof(records)])
        replies += pack_thread("More", [(heading, entry.block) for heading, group in more for entry in group])
        for payload in replies:
            validate_message(payload)
        urls = {m[1] for payload in [parent, *replies] for block in payload["blocks"] for m in block_links(block)}
        return parent, replies, self.urls & urls


def pack_groups(prefix, groups):
    def render():
        return Row((*prefix, *(p for group in groups for p in group.pieces()))).render("slack")

    while len(render()) > 900:
        next(group for group in reversed(groups) if group.parts).drop()
    return render()


def record_number(identifier):
    return int(identifier.split("-")[1])


def natural_list(words):
    if len(words) <= 2:
        return " and ".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def elapsed_hours(now, value):
    stamp = valid_time(value)
    return max(0, int((now - stamp[0]).total_seconds() // 3600)) if stamp else 0


def fresh_stamp(value, today=None):
    stamp = valid_time(value)
    if not stamp:
        return "unknown"
    at = stamp[0]
    day = isoformat(at)[:10]
    return ((short_date(day) + ", ") if day != today else "") + at.strftime("%H:%M UTC")


def cap_rendered(value, limit):
    if len(value) <= limit:
        return value
    # Never split an escaped entity in a composed header.
    prefix = value[:limit-1].rstrip()
    if prefix.rfind("&") > prefix.rfind(";"):
        prefix = prefix[:prefix.rfind("&")]
    return prefix + "…"


def render_links(links):
    return " · ".join(link.render("slack") if isinstance(link, TrustedLink) else link for link in links)


def pack_thread(title, entries):
    if not entries:
        return []
    chunks = []
    header = slack_section(f"*{title}*")
    blocks, current = [header], ""
    for heading, entry in entries:
        heading_block = [slack_section(f"*{heading}*")] if heading else []
        candidate = native_message(title, [*blocks, *(heading_block if heading != current else []), entry])
        try:
            validate_message(candidate)
        except InvalidBlocks:
            if blocks == [header]:
                raise
            chunks.append(native_message(title, blocks))
            blocks = [header, *heading_block, entry]
        else:
            blocks = candidate["blocks"]
        current = heading
    chunks.append(native_message(title, blocks))
    return chunks


def block_links(block):
    kind = block["type"]
    if kind == "section":
        yield from LINK_TOKEN.finditer(block["text"]["text"])
    elif kind == "context":
        for element in block["elements"]:
            yield from LINK_TOKEN.finditer(element["text"])
    elif kind == "container":
        for child in block["child_blocks"]:
            yield from block_links(child)


def build_card(graph, config, now, *, signal_set=None, active_files=None):
    """Return a validated parent, validated replies, and the rendered trusted URLs."""
    return Card(graph, config, now, signal_set, active_files).build()




ENTITY = re.compile(r"&(?:amp|lt|gt);")
ENTITIES = {"&amp;": "&", "&lt;": "<", "&gt;": ">"}
INLINE_TOKEN = re.compile(r"<([^<>\s|]+)\|([^<>]+)>|\*([^*\n]+)\*|\x60([^\x60\n]+)\x60")


def unescape_slack(value):
    return ENTITY.sub(lambda m: ENTITIES[m[0]], value)


def inline(value, urls, *, preview):
    def render(value):
        value = unescape_slack(value)
        return html.escape(value, quote=True) if preview else value

    pieces, start = [], 0
    for match in INLINE_TOKEN.finditer(value):
        pieces.append(render(value[start:match.start()]))
        url, label, bold, code = match.groups()
        if url and url in urls:
            pieces.append(f'<a href="{html.escape(url, quote=True)}">{render(label)}</a>' if preview else render(label))
        elif bold is not None:
            pieces.append(f"<strong>{render(bold)}</strong>" if preview else render(bold))
        elif code is not None:
            pieces.append(f"<code>{render(code)}</code>" if preview else render(code))
        else:
            pieces.append(render(match[0]))
        start = match.end()
    pieces.append(render(value[start:]))
    return "".join(pieces)


def visible_text(parent, urls):
    lines = []
    for block in parent["blocks"]:
        match block["type"]:
            case "section":
                lines.append(inline(block["text"]["text"], urls, preview=False))
            case "context":
                lines.extend(inline(e["text"], urls, preview=False) for e in block["elements"])
            case "container":
                lines.append(block["title"]["text"])
            case "table":
                lines.extend(" | ".join(cell["text"] for cell in row) for row in block["rows"])
    return "\n\n".join(lines)


def render_card_html(parent, replies, urls):
    def escape(value):
        return html.escape(value, quote=True)

    def block_html(block):
        match block["type"]:
            case "section":
                return f'<p>{inline(block["text"]["text"], urls, preview=True)}</p>'
            case "context":
                context = " · ".join(inline(e["text"], urls, preview=True) for e in block["elements"])
                return f"<p><small>{context}</small></p>"
            case "container":
                contents = "".join(block_html(child) for child in block["child_blocks"])
                return f'<details><summary>{escape(block["title"]["text"])}</summary>{contents}</details>'
            case "table":
                rows = []
                for i, row in enumerate(block["rows"]):
                    tag = "th" if i == 0 else "td"
                    cells = "".join(f"<{tag}>{escape(cell['text'])}</{tag}>" for cell in row)
                    rows.append(f"<tr>{cells}</tr>")
                return f'<table>{"".join(rows)}</table>'
        raise InvalidBlocks("Unsupported preview block")

    article = "".join(block_html(block) for block in parent["blocks"])
    thread = "".join(f'<article>{"".join(block_html(b) for b in reply["blocks"])}</article>' for reply in replies)
    raw = escape(json.dumps({"parent": parent, "replies": replies}, ensure_ascii=False, indent=2))
    return (
        '<!doctype html>\n<html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
        '<title>Roadmap card preview</title><style>'
        'body{font:15px/1.45 system-ui,sans-serif;max-width:900px;margin:auto;padding:16px;color:#1d1c1d}'
        'article{border:1px solid #ddd;border-radius:8px;padding:14px;margin:12px 0}'
        'p{white-space:pre-wrap}details{margin:10px 0}summary{cursor:pointer;font-weight:600}'
        'table{border-collapse:collapse;width:100%;table-layout:fixed}th,td{border:1px solid #ddd;'
        'text-align:left;vertical-align:top;padding:5px;overflow-wrap:anywhere}'
        'a{color:#1264a3}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style><body>'
        '<small>Local visual approximation of Slack.</small>'
        f'<article>{article}</article>{thread}<details><summary>Raw Slack JSON</summary>'
        f'<pre>{raw}</pre></details></body></html>\n'
    )
