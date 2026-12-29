"""Read the QA dashboard's published summary of test results: counts and a prerelease tag, no chain text."""

import json
import re
from datetime import timedelta
from urllib.request import Request, build_opener

from .pr_hygiene import RejectRedirects, timestamp

MAX_BYTES = 65536
COUNTS = ("cases", "recorded", "pass", "fail", "blocked", "skipped")
FIELDS = {"schema_version", "generated_at", "network", "contract_id", "release", "newest_prerelease",
          "family_latest", "newest_prerelease_only"}
APP_CODE = re.compile(r"0|[1-9][0-9]{0,8}")
CONTRACT = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
TAG = re.compile(r"v([0-9]{1,4}\.[0-9]{1,4})\.[0-9]{1,4}-((?:dev|alpha|beta|rc)\.[0-9]{1,4})")
COMMIT = re.compile(r"[0-9a-f]{7,40}")
UNAVAILABLE = "QA data unavailable"


def require(condition):
    if not condition:
        raise ValueError("Invalid QA summary")


def record(value, keys):
    require(isinstance(value, dict) and value.keys() == set(keys))
    return value


def matching(value, pattern):
    require(isinstance(value, str) and pattern.fullmatch(value))
    return value


def check_counts(value):
    counts = record(value, COUNTS)
    require(all(type(count) is int and count >= 0 for count in counts.values()))
    require(counts["recorded"] == sum(counts[key] for key in ("pass", "fail", "blocked", "skipped"))
            and counts["recorded"] <= counts["cases"])
    return counts


def check_scope(value):
    scope = record(value, ("totals", "by_app"))
    require(isinstance(scope["by_app"], dict) and all(APP_CODE.fullmatch(code) for code in scope["by_app"]))
    apps = [check_counts(counts) for counts in scope["by_app"].values()]
    totals = check_counts(scope["totals"])
    require(all(totals[key] == sum(app[key] for app in apps) for key in COUNTS))
    return totals


def parse_summary(payload):
    """Accept exactly the published contract, then keep only what the card shows."""
    summary = record(payload, FIELDS)
    require(type(summary["schema_version"]) is int and summary["schema_version"] == 1)
    require(summary["network"] == "testnet")
    matching(summary["contract_id"], CONTRACT)
    timestamp(summary["generated_at"])
    release = matching(summary["release"], re.compile(r"[0-9]{1,4}\.[0-9]{1,4}"))
    newest, tag = summary["newest_prerelease"], None
    if newest is not None:
        record(newest, ("tag", "commit"))
        tag = matching(newest["tag"], TAG)
        require(TAG.fullmatch(tag)[1] == release)
        if newest["commit"] is not None:
            matching(newest["commit"], COMMIT)
    return {"code": None, "release": release, "generated_at": summary["generated_at"],
            "totals": check_scope(summary["family_latest"]), "prerelease": tag,
            "prerelease_totals": check_scope(summary["newest_prerelease_only"])}


def fetch_summary(url):
    request = Request(url, headers={"Accept": "application/json"})
    with build_opener(RejectRedirects()).open(request, timeout=15) as response:
        require(response.status == 200)
        body = response.read(MAX_BYTES + 1)
    require(len(body) <= MAX_BYTES)
    return json.loads(body)


def read_qa(settings, release, *, fetch=None):
    """The counts for `release`, or the reason they cannot be used. QA is informational and never raises."""
    try:
        payload = (fetch or fetch_summary)(settings["url"])
    except ValueError:
        return {"code": "invalid"}
    except Exception:
        return {"code": "unavailable"}
    try:
        summary = parse_summary(payload)
    except Exception:
        return {"code": "invalid"}
    return summary if summary["release"] == release else {"code": "wrong_release"}


def qa_line(qa, release, max_age_hours, now):
    try:
        require(qa["code"] is None and qa["release"] == release)
        generated = timestamp(qa["generated_at"])
        require((now - timedelta(hours=max_age_hours), "000") <= generated <= (now, "000"))
        totals = check_counts(qa["totals"])
        line = (f"QA {release} · {totals['recorded']}/{totals['cases']} recorded · {totals['pass']} pass"
                f" · {totals['fail']} fail · {totals['blocked']} blocked · {totals['skipped']} skipped")
        if qa["prerelease"] is not None:
            label = matching(qa["prerelease"], TAG)
            newest = check_counts(qa["prerelease_totals"])
            result = (f"{newest['pass']} pass of {newest['recorded']} recorded" if newest["recorded"]
                      else "no results yet")
            line += f" · {TAG.fullmatch(label)[2]}: {result}"
    except Exception:
        return UNAVAILABLE
    return line
