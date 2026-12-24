"""Turn verified transcript citations into evidence, notes and inferred actions."""

import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date
from hashlib import sha256
from typing import NamedTuple

from . import actions
from .config import LOGIN
from .graph import available
from .pr_hygiene import timestamp

STOPWORDS = frozenset(("about after before dashpay feature platform protocol quantum release should state "
                       "support token update version wallet which would contract decision identity network").split())
PREFIXES = {"D": ("decisions", "decision"), "Q": ("questions", "question"), "E": ("expectations", "expectation")}
CLASS_ORDER = ("blocked", "slipping", "off_plan", "scope_shift", "on_plan")
SPEAKER = re.compile(r"^\*\*([^*:\n]{2,60}):\*\*[ \t]", re.M)
DONE = re.compile(r"\b(?:done|finished|completed|merged|landed|shipped)\b")
NEGATION = re.compile(r"\b(?:not|never|almost|nearly|until|once|when|if|before|\w+n['\u2019]t)\b")
ADVICE = re.compile(r"\b(?:pr|prs|pull|merge|merges|merged|merging|land|lands|landing|approve|approves|approving)\b")


def meeting_date(entry):
    name = entry.get("name")
    match = re.search(r"[0-9]{4}([/-])[0-9]{2}\1[0-9]{2}", name) if isinstance(name, str) else None
    if match:
        try:
            return date.fromisoformat(match[0].replace("/", "-")).isoformat()
        except ValueError:
            pass
    try:
        return timestamp(entry.get("modified_time"))[0].date().isoformat()
    except ValueError:
        return ""


def _meeting_order(files, identifier):
    entry = files[identifier]
    return meeting_date(entry), timestamp(entry["modified_time"]), identifier


def newest_meeting(files, today):
    eligible = (key for key in files if meeting_date(files[key]) <= today)
    return max(eligible, key=lambda key: _meeting_order(files, key), default=None)


def _words(text):
    return {word for token in re.findall("[a-z0-9]+", (text or "").casefold())
            if len(word := token.removesuffix("s")) >= 5 and word not in STOPWORDS}


def anchors(graph, key, quote):
    text = quote.casefold()
    words = _words(text)
    if key.startswith("gate:"):
        return bool(words & _words(graph["gates"][key[5:]]["label"]))
    if key in graph["epics"]:
        return bool(words & _words(graph["epics"][key]["title"]) or
                    re.search(rf"(?<![a-z0-9])(?:r-|epic\s+){key[2:]}(?![a-z0-9])", text))
    if key in graph["prs"] or key in graph["issues"]:
        node = graph["prs"].get(key) or graph["issues"][key]
        number = key.rsplit("#", 1)[1]
        asks = (node.get("hygiene") or {}).get("asks", ())
        return ((len(number) >= 3 and number in re.findall("[a-z0-9]+", text))
                or any(words & _words(ask["area"]) for ask in asks)
                or len(words & _words(node["title"])) >= 2)
    name, prefix = PREFIXES[key[0]]
    node = graph[name][key]
    return (bool(re.search(rf"(?<![a-z0-9])(?:{key[0].lower()}(?:-|\s+)|{prefix}\s+){key[2:]}(?![a-z0-9])", text))
            or len(words & _words(node.get("what") or node.get("question"))) >= 2)


def in_scope(graph, key):
    if key.startswith("gate:"):
        return graph["gates"][key[5:]]["active"]
    if key in graph["epics"]:
        epic = graph["epics"][key]
        return epic["committed"] or epic["extended"]
    if key in graph["prs"]:
        return graph["prs"][key]["active"]
    return key[0] in PREFIXES and graph[PREFIXES[key[0]][0]][key]["in_scope"]


def done_word(quote):
    text = quote.casefold()
    return any(not NEGATION.search(text, max(0, match.start() - 40), match.start())
               for match in DONE.finditer(text))


def _speaker_key(label):
    return " ".join(label.split()).casefold()


def _speaker(content, quote, start, end, cited):
    # A stored span can point at any occurrence, including one in a different speaker's turn.
    if content.find(quote) != start or content.find(quote, start + 1) != -1:
        return None
    label = None
    for match in SPEAKER.finditer(content):
        if match.start() >= end:
            break
        if match.start() > start:
            return None
        label = match[1]
    return label if label and _speaker_key(label) == _speaker_key(cited) else None


class CitationFact(NamedTuple):
    file_id: str
    sha256: str
    start: int
    end: int
    quote: str
    meeting: str
    speaker: str | None
    speaker_key: str | None
    anchors: frozenset[str]
    done_word: bool


def citation_fact(graph, about, citation, content, entry):
    start, end, quote = citation["start_char"], citation["end_char"], citation["quote"]
    label = _speaker(content, quote, start, end, citation["speaker"])
    return CitationFact(citation["transcript_file_id"], citation["transcript_sha256"], start, end, quote,
                        meeting_date(entry), label, _speaker_key(label) if label else None,
                        frozenset(key for key in about if anchors(graph, key, quote)), done_word(quote))


def opaque_id(row):
    return "A-" + sha256(row.action_id.encode()).hexdigest()[:10]


def neighbors(graph):
    """Index direct graph edges both ways, without turning shared neighbors into links."""
    edges = defaultdict(set)

    def link(a, b):
        edges[a].add(b)
        edges[b].add(a)

    for key, gate in graph["gates"].items():
        for epic in gate["epics"]:
            link("gate:" + key, epic)
    for name in ("decisions", "questions", "expectations", "prs", "issues"):
        for key, node in graph[name].items():
            for epic in node["epics"]:
                link(key, epic)
            for decision in node.get("blocked_by", ()):
                link(key, decision)
    return edges


def normalize(text):
    """Normalize before both filtering and clipping, including on narrower rendering retries."""
    text = " ".join(text.splitlines()).replace("\t", " ")
    return " ".join("".join(c for c in text if unicodedata.category(c) not in {"Cc", "Cf", "Cs"}).split())


def _clip(text, limit):
    return text if limit is None or len(text) <= limit else text[:limit].rstrip() + "…"


class Wording(NamedTuple):
    sentence: str
    topic: str | None = None


@dataclass(frozen=True)
class Signal:
    id: str
    finding: dict
    facts: tuple[CitationFact, ...]
    meeting_order: tuple
    anchored: tuple[str, ...]
    current: bool
    qualifying: str | None
    witness: tuple[str, CitationFact, CitationFact] | None
    allow_action: bool
    restrict_explanation: bool

    @property
    def classification(self):
        return self.finding["classification"]

    @property
    def label(self):
        if self.witness:
            return self.witness[0]
        return self.qualifying or next(iter(self.anchored), None)

    @property
    def proofs(self):
        if not self.witness:
            return self.facts
        pair = self.witness[1:]
        return pair + tuple(c for c in self.facts if c not in pair)

    def wording(self, node_link=None, limit=None):
        """Supply the actual link and current prose limit on each render, including fallback text."""
        action = normalize(self.finding["recommended_action"])
        topic = normalize(self.finding.get("topic", ""))
        clipped = _clip(action, 160 if limit is None else min(160, limit))
        label = _clip(topic, limit)
        if (self.allow_action and action and not any(ADVICE.search(s.casefold()) or re.search(r"\d{3}", s)
                                                     for s in (action, topic, clipped, label))):
            return Wording(clipped, label if not self.label and label else None)
        status = self.classification.replace("_", " ")
        if self.label:
            return Wording(f"Confirm the status of {node_link or self.label} — reported as {status}")
        return Wording(f"Discuss a point reported as {status} — not linked to an item")

    def explanation(self, field, limit=None):
        full = normalize(self.finding.get(field, ""))
        clipped = _clip(full, limit)
        if not full or (self.restrict_explanation and any(ADVICE.search(s.casefold()) for s in (full, clipped))):
            return "mentioned in the standup" if field == "summary" else None
        return clipped


def _witness(scoped, facts, newest):
    verified = [c for c in facts if c.file_id == newest and c.speaker_key]
    triples = ((key, c1, c2) for key in scoped for c1 in verified if key in c1.anchors
               for c2 in verified if c2.speaker_key != c1.speaker_key)

    def priority(triple):
        key, c1, c2 = triple
        return key not in c2.anchors, scoped.index(key), c1.start, c1.end, c2.start, c2.end

    return min(triples, key=priority, default=None)


def make_signal(graph, finding, facts, files, newest):
    lines = sorted({f"{c.file_id}:{c.start}:{c.end}" for c in facts})
    identifier = sha256("\n".join(lines).encode()).hexdigest()[:12]
    past = [c for c in facts if c.meeting <= graph["today"]] or facts
    order = max(_meeting_order(files, c.file_id) for c in past)
    today = date.fromisoformat(graph["today"])

    def recent(day):
        return 0 <= (today - date.fromisoformat(day)).days <= 7

    about = finding.get("about", ())
    anchored = tuple(key for key in about if any(key in c.anchors for c in facts))
    scoped = [key for key in anchored if in_scope(graph, key)]
    qualifying = next((key for key in scoped if any(key in c.anchors and recent(c.meeting) for c in facts)), None)
    current = recent(order[0])
    witness = (_witness(scoped, facts, newest) if current and finding["classification"] == "blocked" else None)
    snapshots = {c["pr_key"] for c in finding["citations"] if c["type"] == "snapshot"}
    touched = snapshots | (set(about) & graph["prs"].keys())
    named = set(re.findall(r"\d{3,}", normalize(finding["recommended_action"] + " " + finding.get("topic", ""))))
    blocked = any(pr["blocked_by"] for key, pr in graph["prs"].items()
                  if key in touched or str(pr["number"]) in named)
    advice = available("land", graph["coverage"])
    return Signal(identifier, finding, facts, order, anchored, current, qualifying, witness,
                  advice and not touched and not finding.get("link_lost"), not advice or blocked)


def coalesce(items):
    def priority(item):
        return (CLASS_ORDER.index(item.classification), -len(item.anchored),
                json.dumps(item.finding, sort_keys=True, separators=(",", ":")))

    winners = {}
    for item in sorted(items, key=priority):
        winners.setdefault(item.id, item)
    return _evidence_order(winners.values())


def _evidence_order(items):
    # Stable sort keeps classification and id as the secondary keys for evidence on the same row.
    ordered = sorted(items, key=lambda s: (CLASS_ORDER.index(s.classification), s.id))
    return tuple(sorted(ordered, key=lambda s: s.meeting_order, reverse=True))


class Note(NamedTuple):
    kind: str
    signal: Signal
    node: str | None
    counts: dict[str, int]


def _open_claim(graph, signal):
    for key in signal.anchored:
        if not any(c.done_word and key in c.anchors for c in signal.facts):
            continue
        if key in graph["epics"]:
            counts = {kind: len(items) for kind, items in graph["epics"][key]["open"].items()}
        elif key in graph["prs"]:
            counts = {"prs": int(graph["prs"][key]["open"] is True)}
        else:
            continue
        if any(counts.values()):
            return Note("Said done, still open", signal, key, counts)
    return None


def _follow_up(signal, canonical, lead):
    candidates = signal.witness[1:] if signal.witness else (c for c in signal.facts if signal.label in c.anchors)
    actor = next((canonical[c.speaker_key] for c in candidates
                  if c.speaker and LOGIN.fullmatch(c.speaker) and c.speaker_key in canonical), lead)
    cls = 0 if signal.witness else 1 if signal.qualifying else 2
    return actions.Action("follow-up", "signal:" + signal.id, (actor,), cls,
                          2 if signal.classification == "blocked" else 1, int(bool(signal.label)),
                          refs=(signal.label,) if signal.label else (), signals=(signal.id,),
                          reason=signal.explanation("reason"), inferred=True, trailing=not signal.label)


class Attachment:
    """Route to individual action ids first, then add evidence to their final batches."""

    def __init__(self, graph, prebatch, signals):
        self.notes = []
        self.unmapped = 0
        self._new = []
        self._evidence = defaultdict(list)
        canonical = actions._canonical_logins(graph)
        lead = canonical.get((graph["release"]["lead"] or "").casefold())
        rows = actions.order(row for row in prebatch if row.cls < 3)
        by_id = {opaque_id(row): row for row in rows}
        for signal in coalesce(signals):
            kind = signal.classification
            if kind == "on_plan":
                if note := _open_claim(graph, signal):
                    self.notes.append(note)
                continue
            if kind == "scope_shift":
                self.notes.append(Note("Scope", signal, signal.label, {}))
                continue
            if not signal.current:
                epic = next((k for k in signal.anchored if k in graph["epics"]), None)
                if epic:
                    self.notes.append(Note("epic", signal, epic, {}))
                continue
            row = by_id.get(signal.finding.get("supports"))
            if row is None:
                row = next((r for r in rows if r.target in signal.anchored), None)
            if row is not None:
                self._evidence[row.action_id].append(signal)
                continue
            if kind == "off_plan" and available("track", graph["coverage"]):
                pr = next((pr for k in signal.anchored if (pr := graph["prs"].get(k))
                           and pr["open"] is True and not pr["epics"] and pr["author"]), None)
                if pr:
                    author = canonical[pr["author"].casefold()]
                    target = "track:author:" + author.casefold()
                    if any(r.action_id == target for r in rows):
                        self._evidence[target].append(signal)
                    else:
                        self._new.append(actions.Action("track", "signal:" + signal.id, (lead,), 1, 1, 1,
                                                       refs=(pr["key"],), facts=(("author", author),),
                                                       signals=(signal.id,), inferred=True))
                    continue
            if signal.anchored or signal.finding.get("topic") or signal.finding.get("link_lost"):
                self._new.append(_follow_up(signal, canonical, lead))
            else:
                self.unmapped += 1

    def __call__(self, rows):
        result = []
        for row in rows:
            evidence = [s for member in row.members or (row,) for s in self._evidence.get(member.action_id, ())]
            if evidence:
                ordered = _evidence_order(evidence)
                row = replace(row, signals=tuple(s.id for s in ordered),
                              reason=None if row.members else ordered[0].explanation("reason"))
            result.append(row)
        return result + self._new


def attacher(graph, prebatch, signals):
    return Attachment(graph, prebatch, signals)
