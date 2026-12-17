"""Read the independent operator's receipt alongside the existing host proof.

No network, shell, DB writes or owner-facing acceptance path. Operator trust
is the same as for status.json. Only redacted repository references leave here.
"""
from datetime import datetime, timezone

from nosale_mcp import runtime_evidence as host
from .release_evidence import ROOT


def _positive_id(value):
    return type(value) is int and 0 < value < 10**20


def _valid(row):
    fields = {"version", "sha", "verified_at", "accepted_at", "ci_run",
              "review_comment", "rollback_comment", "runtime_comment",
              "reviewer_id", "implementer_id", "checks"}
    if type(row) is not dict or set(row) != fields:
        return False
    if type(row["version"]) is not int or row["version"] != 1 or not host.match(host.SHA, row["sha"]):
        return False
    if not all(_positive_id(row[k]) for k in fields - {"version", "sha", "checks"}):
        return False
    return (row["reviewer_id"] != row["implementer_id"]
            and row["verified_at"] <= row["accepted_at"]
            and row["checks"] == {"django-tests": "success", "postgres-tests": "success",
                                 "browser-e2e": "success", "independent_review": "approved",
                                 "rollback": "verified", "runtime": "verified"})


def current_review(now):
    timestamp = now.timestamp()
    row, error = host._read(host.ROOT / "standard-review.json", _valid, 0)
    if error or row["accepted_at"] > timestamp:
        return None
    status = host.read_status(now=timestamp)
    if status["status"] != "observed" or status["public_health"] != "pass":
        return None
    release = status["release"]
    if (release["checkout_sha"] != row["sha"]
            or release["tracked_source_verified_at"] != row["verified_at"]
            or any(s["health"] != "healthy" for s in status["services"].values())):
        return None
    return dict(
        date=datetime.fromtimestamp(row["accepted_at"], timezone.utc).date().isoformat(),
        scope="Standard / " + row["sha"],
        source=ROOT + "issues/12#issuecomment-" + str(row["review_comment"]),
        summary="Оператор подтвердил CI, независимое ревью, откат и приёмку. Версия сверена с отчётом сервера.",
        ci=ROOT + "actions/runs/" + str(row["ci_run"]),
        rollback=ROOT + "issues/12#issuecomment-" + str(row["rollback_comment"]),
        runtime=ROOT + "issues/12#issuecomment-" + str(row["runtime_comment"]),
    )
