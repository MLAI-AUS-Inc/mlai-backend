"""Setup doctor: one cause and one next move for every startup that is not Ready.

Stage 1 (11 Dec 2026) is read-only. ``diagnose`` is a pure function from a
small set of saved facts to one row of ``CAUSES``. ``collect`` reads those
facts with bounded scalar queries and never writes. ``report`` runs both over
every connected startup whose readiness record is not ``ready``.

The step the Prepare chain believes it is on is deliberately not an input.
MLAI's own setup sat on "waiting for deployment" for 4,366 attempts after its
pull request had merged and gone live, because every retry asked the same step
the same question. The doctor asks what is true instead: is the setup pull
request merged, does the live page carry our marker, is there a target.

``owner`` says who moves next. ``us`` means a repair this code can apply with
no person (named in ``repair``; none is applied in stage 1), ``founder`` means
one named founder action, ``staff`` means a person at MLAI.
"""
from __future__ import annotations

from datetime import timedelta

from django.db.models import F
from django.utils import timezone

from .activation import mapping

# cause: (owner, repair, plain description)
CAUSES = {
    "github_access_lost": ("founder", "", "GitHub access was removed or the connection is off."),
    "not_started": ("founder", "", "GitHub is connected and setup has not been started."),
    "with_staff": ("staff", "", "Staff already own this setup."),
    "merged_live_not_recorded": ("us", "rederive_ready", "The setup is merged and live, and we still say it is not ready."),
    "merged_not_live": ("us", "check_host_deploy", "The setup is merged and the live page does not show it yet."),
    "merged_live_unknown": ("us", "probe_live_page", "The setup is merged and nobody has looked at the live page."),
    "approved_no_pull_request": ("us", "reopen_pull_request", "The founder approved and no pull request exists."),
    "publish_waiting_on_github": ("founder", "", "The pull request is open and needs an approval on GitHub."),
    "preview_out_of_date": ("us", "rebuild_preview", "The founder's code moved after the preview was built."),
    "waiting_for_founder_review": ("founder", "", "The preview is ready and the founder has not reviewed it."),
    "founder_action": ("founder", "", "Setup named one action for the founder."),
    "setup_approach_failed": ("us", "next_approach", "This way of setting up failed; another has not been tried."),
    "stopped_on_passing_fault": ("us", "restart_setup", "Setup stopped for good on a fault that would have passed on a later try."),
    "repairs_exhausted": ("staff", "", "Our automatic repairs ran and setup still stops."),
    "unsupported": ("staff", "", "Setup stopped on something the code cannot fix."),
    "repeating_without_progress": ("us", "rediagnose", "The same step has repeated many times with no change."),
    "working": ("us", "", "Setup is running and has moved recently."),
    "unknown": ("staff", "", "No known cause matches."),
}

REPAIRS_KEY = "doctor_repairs_v1"
MAX_REPAIRS = 2
REPEAT_ATTEMPTS = 10
STALE_AFTER = timedelta(minutes=30)
AWAITING = {"awaiting_approval", "approval_required", "needs_review", "code_review_ready"}
STOPPED = {"failed", "blocked", "stopped", "denied", "needs_attention"}
OUR_CLASSES = {"strategy", "repairable"}
# Actions that only ask the founder to open or press our own step again. A stop
# that offers one of these is still ours: on 11 Dec 2026 five of ten startups
# that were not Ready had sat for 9 to 43 days behind "open the run" or "retry".
HANDBACK_ACTIONS = {"open_run", "retry", "restart", "inspect_goal", "prepare", "scan", "verify"}


def _row(cause, facts):
    owner, repair, description = CAUSES[cause]
    return {"cause": cause, "owner": owner, "repair": repair, "description": description,
            "stale": bool(facts.get("idle_seconds", 0) >= STALE_AFTER.total_seconds() and owner == "us")}


def diagnose(facts: dict) -> dict:
    """Map saved facts to exactly one row of ``CAUSES``. No reads, no writes."""
    facts = mapping(facts)
    if facts.get("connection_state") in {"revoked", "disconnected"}:
        return _row("github_access_lost", facts)
    if facts.get("staff_fixing"):
        return _row("with_staff", facts)
    if not facts.get("operation_state") and not facts.get("run_status"):
        return _row("not_started", facts)
    if facts.get("merged"):
        live = facts.get("marker_live")
        return _row("merged_live_not_recorded" if live is True else "merged_not_live" if live is False else "merged_live_unknown", facts)
    if facts.get("approved") and not facts.get("has_pull_request"):
        return _row("approved_no_pull_request", facts)
    if facts.get("approved") and facts.get("has_pull_request"):
        return _row("publish_waiting_on_github", facts)
    if facts.get("run_status") in AWAITING:
        preview, head = facts.get("preview_source_sha"), facts.get("observed_sha")
        if preview and head and preview != head:
            return _row("preview_out_of_date", facts)
        return _row("waiting_for_founder_review", facts)
    failure_class = facts.get("failure_class")
    action = facts.get("user_action")
    if failure_class == "needs_user" or (action and action not in HANDBACK_ACTIONS):
        return _row("founder_action", facts)
    stopped = facts.get("operation_state") in STOPPED or (facts.get("run_status") in STOPPED and facts.get("operation_state") != "running")
    if stopped and failure_class in OUR_CLASSES | {"transient"} and (facts.get("repairs_applied") or 0) >= MAX_REPAIRS:
        return _row("repairs_exhausted", facts)
    if stopped and failure_class in OUR_CLASSES:
        return _row("setup_approach_failed", facts)
    if stopped and failure_class == "transient":
        return _row("stopped_on_passing_fault", facts)
    if stopped:
        return _row("unsupported" if failure_class == "unsupported" else "unknown", facts)
    if facts.get("operation_state") in {"pending", "running"}:
        if (facts.get("attempts") or 0) >= REPEAT_ATTEMPTS:
            return _row("repeating_without_progress", facts)
        return _row("working", facts)
    return _row("unknown", facts)


def repair_history(op) -> list:
    """The doctor's own repair rows on ``op``'s receipt, oldest first."""
    rows = mapping(getattr(op, "receipt", None)).get(REPAIRS_KEY)
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _latest_setup_run(connection):
    from workflow_runs.models import ContentFactoryRun
    return (ContentFactoryRun.objects.filter(organization_id=connection.organization_id, workflow="article_system_setup",
                                             run_request__website_connection_id=str(connection.pk),
                                             run_request__connection_generation=connection.generation)
            .order_by("-created_at").first())


def collect(connection, *, now=None, probe=None) -> dict:
    """Read the facts ``diagnose`` needs for one connection. Never writes.

    ``probe(connection, run)`` may return ``True``/``False`` for "the live
    articles page carries the merged setup's marker"; without it the fact is
    ``None`` and the diagnosis says nobody has looked.
    """
    from . import website_setup_preview as preview
    from . import website_staff_fixing as staff
    from .website_connections import observed_source_sha

    now = now or timezone.now()
    op = (connection.operations.filter(generation=connection.generation, action__in=("prepare", "setup", "resume"))
          .order_by("-created_at").first())
    run = _latest_setup_run(connection)
    receipt = mapping(op.receipt) if op else {}
    failure = mapping(receipt.get("failure"))
    result = mapping(run.result) if run else {}
    setup = mapping(result.get("article_system_setup"))
    saved_preview = mapping(result.get(preview.KEY))
    merged = bool(receipt.get("merged_setup_run_id")) or "merged" in {result.get("merge_status"), setup.get("merge_status")}
    # A retrying step touches its row on every attempt, so its age counts from when it started.
    op_moved = (op.created_at if op.attempts >= REPEAT_ATTEMPTS else op.updated_at) if op else None
    moved = max((value for value in (op_moved, getattr(run, "updated_at", None)) if value), default=None)
    facts = {
        "connection_state": connection.state,
        "has_target": connection.targets.filter(generation=connection.generation).exists(),
        "verified": bool(connection.verified_sha),
        "observed_sha": observed_source_sha(connection),
        "operation_state": op.state if op else "",
        "operation_status": str(receipt.get("status") or "")[:60],
        "attempts": op.attempts if op else 0,
        "failure_class": str(failure.get("failure_class") or receipt.get("failure_class") or "")[:40],
        "stop_code": str(failure.get("code") or receipt.get("reason_code") or receipt.get("error_code") or "")[:128],
        "user_action": str(mapping(receipt.get("user_action")).get("id") or "")[:60],
        "staff_fixing": bool(op and staff.active(op)),
        "repairs_applied": sum(1 for row in repair_history(op) if row.get("outcome") == "applied"),
        "run_status": run.status if run else "",
        "approved": bool(result.get(preview.APPROVED)) and not merged,
        "has_pull_request": bool(result.get("pr_url") or setup.get("pr_url") or result.get("pr_number") or setup.get("pr_number")),
        "preview_source_sha": str(saved_preview.get("source_sha") or "")[:64],
        "merged": merged,
        "marker_live": None,
        "idle_seconds": int((now - moved).total_seconds()) if moved else 0,
    }
    if merged and probe is not None:
        facts["marker_live"] = probe(connection, run)
    return facts


def live_marker_probe(connection, run):
    """Fetch the public articles page once and look for the merged setup's marker.

    Returns ``None`` when the run names no marker or route, or the page cannot
    be read: an unreadable page is not evidence either way.
    """
    from . import website_live_verification as live
    from .website_live_fetch import fetch_live_route
    from .website_contract import WebsiteAuthorityError

    result = mapping(getattr(run, "result", None))
    for row in result.get("publish_targets") or []:
        row = mapping(row)
        contract = {**mapping(row.get("contract")), **{key: row[key] for key in ("live_marker", "route_path", "public_path", "route_template") if key in row}}
        digest, route = live.artifact_digest(contract), live.listing_route(contract)
        domain = str(connection.organization.domain or "").strip().lower()
        if not digest or not route or not domain:
            continue
        try:
            body, headers = fetch_live_route(f"https://{domain}{route}", domain)
        except (WebsiteAuthorityError, OSError):
            return None
        return live.marker_present(digest, body, headers)
    return None


def report(*, limit=500, probe=None, now=None, organization_id=None) -> dict:
    """Diagnose every connected startup that is not Ready. Read-only."""
    from .website_models import WebsiteConnection

    now = now or timezone.now()
    rows = (WebsiteConnection.objects.select_related("organization")
            .filter(organization__content_config__website_connection_id=F("pk"), website_setup=None)
            .exclude(readiness__state="ready").order_by("created_at"))
    if organization_id:
        rows = rows.filter(organization_id=organization_id)
    startups, counts = [], {}
    for connection in rows[:limit]:
        facts = collect(connection, now=now, probe=probe)
        verdict = diagnose(facts)
        counts[verdict["cause"]] = counts.get(verdict["cause"], 0) + 1
        startups.append({"organizationId": connection.organization_id, "domain": connection.organization.domain,
                         "connectionId": str(connection.pk), **verdict,
                         "facts": {key: facts[key] for key in ("operation_state", "operation_status", "attempts", "failure_class", "stop_code",
                                                               "run_status", "merged", "marker_live", "has_target", "verified", "idle_seconds")}})
    owners = {}
    for item in startups:
        owners[item["owner"]] = owners.get(item["owner"], 0) + 1
    return {"version": 1, "checkedAt": now.isoformat(), "notReady": len(startups), "byCause": dict(sorted(counts.items(), key=lambda kv: -kv[1])),
            "byOwner": owners, "startups": startups}
