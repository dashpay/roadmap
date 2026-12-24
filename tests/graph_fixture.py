"""Deterministic inputs for the roadmap graph and its consumers."""

from datetime import UTC, datetime, timedelta

from dash_roadmap.config import TeamConfig
from dash_roadmap.pr_hygiene import ENDPOINTS, HygieneSnapshot, isoformat

NOW = datetime(2026, 12, 21, 9, tzinfo=UTC)
STAMP = isoformat(NOW)
REPO = "example-org/app"


def key(number):
    return f"{REPO}#{number}"


def target(number, kind="issue", **extra):
    return {"kind": kind, "repo": REPO, "number": number, **extra}


def item(number, kind="issue", state="open"):
    identity = ({"kind": kind, kind: number} if kind in {"decision", "question", "expectation"}
                else target(number, kind))
    result = {"item": identity}
    if state is not None and kind in {"pullRequest", "issue"}:
        result["seen"] = {"title": f"Example work {number}", "state": state,
                          "closedAt": STAMP if state in {"completed", "merged", "closed"} else None}
    return result


def epic(number, *, items=(), holds=(), state="open", milestone=None):
    return {"epic": {"id": f"R-{number}", "title": f"Example milestone {number}", "project": REPO,
                     "anchor": {"repo": REPO, "number": number + 1000}, "state": {"state": state},
                     "observed": {"milestone": milestone, "open": False}, "items": list(items)},
            "inTheWay": {"decisions": list(holds), "questions": [], "expectations": []}}


def link(number, kind="pullRequest", state="open", direction="blocks"):
    return {"direction": direction,
            "target": target(number, kind, observed={"state": state})}


def decision(number, *, level="medium", links=(), irreversible=False, age=48, frees=0):
    return {"decision": {"id": f"D-{number}", "visibility": "team", "question": f"Choose option {number}",
                         "status": {"state": "needsYou"}, "decider": "decider-e",
                         "cannotBeUndone": irreversible, "links": list(links),
                         "createdAt": isoformat(NOW - timedelta(hours=age))},
            "level": level, "frees": {"pullRequests": frees}}


def question(*blocks, number=21):
    return {"question": {"id": f"Q-{number}", "question": "Which sample should we use?",
                         "state": {"state": "asked"}, "blocks": list(blocks), "createdAt": STAMP},
            "waitsOn": "dev-sample", "responseOverdue": True}


def expectation(*about, number=31, due="2027-01-20", state="agreed", actor=None):
    return {"expectation": {"id": f"E-{number}", "what": "Deliver a sample",
                            "state": {"state": state}, "about": list(about), "due": due,
                            "expectedOf": actor or {"kind": "person", "login": "dev-sample"}},
            "waitsOn": None}


def payloads(*, epics=(), decisions=(), questions=(), expectations=()):
    return {"roadmap": {"categories": [{"epics": list(epics)}], "uncategorized": []},
            **{name: {"items": list(values), "nextCursor": None}
               for name, values in (("decisions", decisions), ("questions", questions),
                                    ("expectations", expectations))}}


def config():
    gates = {}
    for label, ids, due in (("Testing", range(101, 110), "2026-12-15"),
                            ("Release", [110, 111], "2027-01-15")):
        identifier = f"5.2/{label.lower()}"
        gates[identifier] = {"id": identifier, "label": label, "name": label, "release": "5.2",
                             "epics": [f"R-{i}" for i in ids], "target_date": due,
                             "blocking": True, "active": True}
    releases = {"5.2": {"milestone": "v5.2.0", "branches": ["release-branch"]},
                "5.3": {"milestone": "v5.3.0", "branches": ["next-branch"]}}
    return TeamConfig("platform", "Sample team", {"repos": {REPO: {"tracked_branches": ["release-branch"], "milestone_prefixes": []}},
                       "primary_repo": REPO},
                      {"max_snapshot_age_hours": 3}, {}, {}, "5.2", ["Testing", "Release"],
                      releases, {}, {}, {}, overlay={"lead": "lead-a", "gates": gates})


def gh_identity(number, repo=REPO):
    return {"id": f"example-{number}", "number": number, "repository": {"nameWithOwner": repo}}


def live(number, *, base="release-branch", head=None, fork=False, author="dev-b",
         draft=False, closing=(), milestone=None):
    return gh_identity(number) | {"title": f"Sample change {number}", "baseRefName": base,
                                  "headRefName": head, "isCrossRepository": fork, "isDraft": draft,
                                  "author": {"login": author}, "closing_issues": list(closing),
                                  "milestone": {"title": milestone} if milestone else None}


def world():
    items = {101: [item(901)], 102: [item(902), item(903), item(801, "pullRequest"), item(802, "pullRequest")],
             106: [item(904), item(803, "pullRequest")], 107: [item(905)], 108: [item(906)],
             109: [item(804, "pullRequest")], 110: [*(item(n, state="completed") for n in range(908, 912)),
                                                    item("D-12", "decision")],
             111: [item(907), item(805, "pullRequest")],
             120: [item(n, "pullRequest") for n in (806, 807, 808)], 130: [item(830, "pullRequest")]}
    holds = {101: [1, 2, 3, 4, 5], 102: [3, 6], 106: [7], 107: [8, 9],
             108: [10], 109: [11], 110: [12], 120: [13], 130: [15]}
    epics = [epic(n, items=items.get(n, ()), holds=[f"D-{d}" for d in holds.get(n, ())],
                  milestone="v5.3.0" if n == 130 else None) for n in [*range(101, 112), 120, 130]]
    decisions = [decision(n, level="low" if n in (7, 10) else "medium") for n in range(1, 12)]
    decisions += [
        decision(12, links=[link(805)], irreversible=True, age=8, frees=1),
        decision(13, level="high", links=[link(p) for p in (806, 807, 808)], irreversible=True, age=7, frees=3),
        decision(14, level="high", links=[link(809)], age=6, frees=1),
        decision(15, level="high", frees=1),
        decision(16),
    ]
    rows = {
        801: ("dev-b", "ready-for-human", "late", 42), 802: ("dev-b", "waiting-bots", "ok", 2),
        803: ("dev-c", "draft", None, 30), 804: ("dev-c", "draft", None, 1584),
        805: ("dev-b", "waiting-self-review", "ok", 24),
        **dict.fromkeys((806, 807, 808), ("lead-a", "waiting-author", "ok", 9)),
        809: ("dev-i", "waiting-author", "late", 80),
        810: ("dev-b", "ready-for-human", "late", 60), 811: ("dev-b", "ready-for-human", "ok", 60),
        **dict.fromkeys((812, 813), ("dev-c", "ready-for-human", "ok", 60)),
        814: ("dev-g", "waiting-author", "late", 100), 815: ("dev-h", "waiting-author", "very-late", 500),
        **dict.fromkeys((820, 821, 822), ("dev-f", "waiting-author", "ok", 3)),
        823: ("dev-f", "draft", None, 3), 830: ("dev-c", "waiting-author", "very-late", 900),
    }
    live_prs, feed_rows = {}, {}
    for n, (author, stage, lateness, age) in rows.items():
        live_prs[REPO, n] = live(n, author=author, draft=stage == "draft",
                                base="next-branch" if n == 830 else "release-branch")
        asks = ([{"area": "core", "approvers": ["decider-e", "lead-a"]}] if n == 801 else
                [{"area": "storage", "approvers": ["rev-d"]}] if 810 <= n <= 813 else [])
        feed_rows[REPO, n] = {"stage": stage, "engine_state": stage, "lateness": lateness, "asks": asks,
                             "objectors": [], "since": isoformat(NOW - timedelta(hours=age))}
    feed = HygieneSnapshot(available=True, generated_at=STAMP, endpoint_timestamps=dict.fromkeys(ENDPOINTS, STAMP),
                           repo_data={REPO: {"data_as_of": STAMP}}, prs=feed_rows)
    return config(), payloads(epics=epics, decisions=decisions), live_prs, feed


def shuffled_maps(value, rng):
    """Copy a graph with a fresh insertion order in every map."""
    if isinstance(value, dict):
        keys = list(value)
        rng.shuffle(keys)
        return {key: shuffled_maps(value[key], rng) for key in keys}
    if isinstance(value, list):
        return [shuffled_maps(item, rng) for item in value]
    return value


STANDUP = "standup-example"
FOLDER = "example-folder-0001"
SLIPPING = "The 805 activation work will not land this week"


def meetings(guard, *entries):
    """Seed a local cursor and return a citation builder for these documents."""
    from hashlib import sha256

    from dash_roadmap.drive_transcripts import CURSOR, empty_cursor

    cursor = empty_cursor("platform", FOLDER)
    for identifier, day, content in entries or [(STANDUP, "2026-12-21", "**Dev Example:** " + SLIPPING)]:
        path = f"transcripts/{identifier}.txt"
        data = content.encode()
        guard.write_bytes(path, data)
        cursor["files"][identifier] = {"name": f"Standup {day}", "mime_type": "text/plain",
                                       "modified_time": STAMP, "saved_file": path,
                                       "sha256": sha256(data).hexdigest(), "byte_size": len(data)}
    guard.write_json(CURSOR, cursor)

    def cite(quote=SLIPPING, speaker="Dev Example", identifier=STANDUP):
        return {"type": "transcript", "transcript_file_id": identifier,
                "transcript_sha256": cursor["files"][identifier]["sha256"], "speaker": speaker, "quote": quote}

    return cite


def report(*findings):
    return {"schema_version": 1, "team": "platform", "snapshot_generated_at": STAMP,
            "findings": list(findings)}


def signal_finding(*citations, **fields):
    return {"classification": "slipping", "summary": "Activation is late.",
            "recommended_action": "Check the activation date.", "citations": list(citations),
            "about": [key(805)]} | fields


def signal_snapshot(graph):
    pr = {"key": key(801), "title": "Example review", "stage": "ready-for-human",
          "since": "2026-12-19T15:00:00Z", "lateness": "late", "blockers": ["reviewer"]}
    return {"team": "platform", "generated_at": STAMP, "active_release": "5.2", "active_gates": [],
            "epics": [{"key": "5.2/sample", "title": "Sample epic", "gate": "Testing",
                       "status": "Open", "health": "Good", "owners": [], "linked_prs": [pr]}],
            "unmapped_prs": [pr | {"key": key(802)}], "graph": graph}
