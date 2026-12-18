"""One read-only founder outcome for a stopped website preview.

An owner action, a staff assignment and a delivered Roo message are three
different facts. None of them is a render, approval or permission to publish.
"""
import re

from django.conf import settings

from . import article_roo_alerts as alerts
from .website_content_files import HANDOFF, STATE, setup_delivered_not_live
from .website_goal import mapping

COPY = {
    "paused": ("Preview paused", "We couldn’t verify how new posts will appear on your website."),
    "queued": ("Review requested", "Your request is waiting for delivery to the MLAI team."),
    "acknowledged": ("MLAI has your request", "The MLAI team received the preview issue."),
    "review_required": ("Review setup details", "A change is needed before we can show a preview."),
}


def _current_review(op, run_id, files):
    """Only expose an action belonging to the latest setup of this site."""
    from workflow_runs.models import ContentFactoryRun
    from .website_connections import _current_run_scope_filter, observed_source_sha, scoped_run_contract
    from .website_journey import current_operation
    from .website_operations import deletion_epoch

    site = op.connection
    if not run_id or site.state != "connected" or site.generation != op.generation:
        return None
    current = current_operation(site)
    if not current or current.pk != op.pk or current.state != op.state or current.receipt != op.receipt:
        return None
    child = ContentFactoryRun.objects.filter(
        _current_run_scope_filter(site), organization_id=site.organization_id,
        workflow="article_system_setup").order_by("-created_at", "-pk").first()
    if not child or child.run_id != run_id or child.status in ("cancelled", "denied"):
        return None
    ladder = mapping(setup_delivered_not_live(child.result))
    if ladder.get("outcome") != op.receipt.get("status") or child.approval_state == "denied":
        return None
    try:
        source = scoped_run_contract(child)
    except (TypeError, ValueError):
        return None
    head = observed_source_sha(site)
    if (source.get("website_connection_id") != str(site.pk)
            or type(source.get("connection_generation")) is not int
            or source.get("connection_generation") != site.generation
            or type(source.get("deletion_epoch", 0)) is not int
            or source.get("deletion_epoch", 0) != deletion_epoch(site)
            or head and source.get("expected_source_sha") != head):
        return None
    change = {"state": "review_required", "runId": run_id}
    url = files.get("pr_url")
    recorded = mapping(ladder.get("content_files"))
    if (files.get("run_id") != run_id or (url or "") != (recorded.get("pr_url") or "")
            or child.pr_url and child.pr_url != url):
        return None
    if url:
        repo = site.github_repo
        if (isinstance(url, str) and isinstance(repo, str)
                and re.fullmatch(r"[a-zA-Z0-9-]{1,39}/[a-zA-Z0-9._-]{1,100}", repo)
                and re.fullmatch(rf"https://github\.com/{re.escape(repo)}/pull/[1-9][0-9]{{0,9}}", url, re.I | re.ASCII)):
            number = int(url.rsplit("/", 1)[1])
            if all(type(item.get("pr_number", number)) is int and item.get("pr_number", number) == number
                   for item in (recorded, files)):
                return {**change, "reviewUrl": f"https://github.com/{repo}/pull/{number}"}
        return None
    action = mapping(op.receipt.get("user_action"))
    if (op.state == "needs_user" and action.get("id") == "review_setup" and action.get("run_id") == run_id
            and child.status in ("needs_review", "awaiting_approval", "approval_required")):
        return change
    return None


def project(op):
    """Never derive success, work in progress or staff delivery from prose."""
    if op.action != "prepare" or op.state not in ("needs_attention", "stopped", "needs_user"):
        return None
    receipt = mapping(op.receipt)
    status = receipt.get("status")
    notice = None
    if status not in (HANDOFF, STATE) and settings.ARTICLES_RECOVERY_ENABLED:
        from .article_recovery import requested_review
        notice = requested_review(op)
    if not notice and status not in (HANDOFF, STATE, "staff_fixing"):
        return None
    if status == "staff_fixing" and op.state == "needs_user":
        return None
    files = mapping(receipt.get("content_files")) if status != "staff_fixing" else {}
    run_id = files.get("run_id") or receipt.get("child_run_id") or receipt.get("setup_run_id")
    if (not isinstance(run_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,99}", run_id)
            or any(receipt.get(k) not in (None, "", run_id) for k in ("child_run_id", "setup_run_id"))):
        return {"state": "paused"}
    if status != "staff_fixing" and (files.get("pr_url") or op.state == "needs_user"):
        return _current_review(op, run_id, files) or {"state": "paused"}
    if not notice and status != STATE:
        notice = alerts.delivery_status(op=op)
    return {"state": "paused", "runId": run_id, **(notice or {})}


def apply_to_status(result, journey, op):
    """Keep both projections on one snapshot, including on a P2 rollout."""
    operation = mapping(mapping(journey).get("operation"))
    if (operation.get("id") != str(op.pk) or operation.get("state") != op.state
            or operation.get("updatedAt") != op.updated_at.isoformat()):
        return
    recovery = mapping(operation.get("previewRecovery"))
    state = recovery.get("state")
    if state not in COPY:
        return
    title, message = COPY[state]
    result.pop("copyId", None)
    result.update(previewRecovery=recovery, title=title, message=message, nextAttemptAt=None)
    if state != "review_required" or recovery.get("reviewUrl"):
        result.update(state="stopped", action=None)
