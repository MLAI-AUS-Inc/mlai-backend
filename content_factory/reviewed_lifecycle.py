"""Private reviewed-order receipts. Reads never collect a draft, start a job, or settle an account."""
from __future__ import annotations

import logging

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from founder_articles import progress, publishing, unwritten
from founder_articles.document import NO_PICTURE, current_notes
from workflow_runs.models import ContentFactoryRun

from . import first_article_entitlement as grants
from .article_briefs import BriefError
from .article_briefs_store import locked_briefs
from .dispatch_models import ContentFactoryDispatchOutbox
from .founder_article_controls import article_controls
from .founder_journey import is_hidden_run, writing_facts
from .research_delivery import DELIVERY_KEY
from .research_history import DELIVERED
from .reviewed_library import library
from .service_capabilities import reviewed_start_enabled
from .reviewed_settlement import (
    FAILED, ORDER, SETTLEMENT, original_spend, read_spends, retry_research_settlements, returned, settle_reviewed_research,
)

__all__ = ("active_orders", "receipt", "receipts", "library", "control", "settle_reviewed_research", "reconcile_reviewed_orders")
logger = logging.getLogger(__name__)
CONTROL = "reviewed_control_v1"


def _scope(context, user):
    rows = ContentFactoryDispatchOutbox.objects.filter(
        organization=context.organization, payload__reviewed_order_v1__company_id=str(context.company.pk),
        payload__reviewed_order_v1__user_id=user.pk, payload__request__roo_points_requested_by_user_id=user.pk,
    )
    return rows if context.role == "owner" else rows.filter(payload__reviewed_order_v1__product="article")


def active_orders(context, user):
    """Restore all pending orders and the 20 most recent, even after a change to the working brief."""
    with locked_briefs(context, user) as scope:
        return _orders(scope._context, user)


def _orders(context, user):
    rows = _scope(context, user).order_by("-created_at", "-pk")
    recent = rows.values("pk")[:20]
    live = ContentFactoryRun.objects.filter(organization=context.organization).filter(
        Q(status__in=("queued", "running", "pending", "processing", "starting", "in_progress"))
        | Q(run_request__saved_article=True, founder_article__isnull=True, status__in=("completed", "failed", "blocked"),
            result__article_terminal_refund__isnull=True)
        | Q(result__reviewed_settlement_v1__state__in=("refund_pending", "release_pending"))
        | Q(result__reconciliation_refund_pending=True)
    ).values("run_id")
    return list(rows.filter(
        Q(pk__in=recent) | Q(run_id__in=live) | Q(state__in=("pending", "delivering", "awaiting_resolution", "refund_pending"))
        | Q(payload__reviewed_control_v1__state="stopping")
        | Q(payload__reviewed_control_v1__state="stopped", payload__reviewed_control_v1__action="switch")
    ))


class _Snapshot:
    """Batch private workspace lookups under a single membership check. Never cache beyond the request."""

    def __init__(self, context, rows):
        org = context.organization
        ids = [row.run_id for row in rows if row.run_id and row.run_id != row.client_request_id]
        runs = ContentFactoryRun.objects.filter(organization=org, domain=org.domain, run_id__in=ids)
        self.runs = {run.run_id: run for run in runs}
        article_ids = [self.runs[row.run_id].pk for row in rows
                       if row.payload[ORDER]["product"] == "article" and row.run_id in self.runs]
        articles = publishing.of(org).defer(None).filter(run_id__in=article_ids)
        self.articles = {article.run_id: article for article in articles}
        self.spends = read_spends(rows)
        self.grants = grants._rows(org.pk) if any(grants.entitled_request(row.payload["request"]) for row in rows) else None


def receipts(context, user):
    """Project pending and recent receipts without reacquiring the startup lock for each order."""
    with locked_briefs(context, user) as scope:
        current = scope._context
        rows = _orders(current, user)
        if not rows:
            return []
        snapshot = _Snapshot(current, rows)
        return [_receipt(current, user, row, scope._config, snapshot=snapshot) for row in rows]


def _resolve_run(context, row, *, lock=False, snapshot=None):
    if not row.run_id or row.run_id == row.client_request_id:
        return None
    from .run_state import ARTICLE_WORKFLOWS
    workflows = ARTICLE_WORKFLOWS if row.payload[ORDER]["product"] == "article" else (row.payload["workflow"],)
    if snapshot is not None and not lock:
        run = snapshot.runs.get(row.run_id)
        if run and run.workflow in workflows and (run.run_request or {}).get("client_request_id") == row.client_request_id:
            return run
        return None
    runs = ContentFactoryRun.objects
    if lock:
        runs = runs.select_for_update()
    return runs.filter(organization=context.organization, domain=context.organization.domain, run_id=row.run_id,
                       workflow__in=workflows, run_request__client_request_id=row.client_request_id).first()


def _payment(row, run, state, user, snapshot):
    meta = row.payload[ORDER]
    request = row.payload["request"]
    result = (run.result or {}) if run else {}
    decision = (result.get(SETTLEMENT) or {}).get("state")
    amount = meta["quote"]["price"]
    if amount:
        spend = original_spend(row, spends=snapshot.spends if snapshot else None)
        if not spend:
            return "pending"
        credited = spend.credited if snapshot else returned(spend)
        if credited:
            return "refunded"
        if (decision in ("refunded", "refund_pending") or row.state == "refund_pending"
                or result.get("reconciliation_refund_pending")):
            return "refund_pending"
        if row.state == "failed" or state in ("failed", "stopped"):
            return "pending"
        return "retained" if state in ("partial", "ready") else "charged"
    if not grants.entitled_request(request):
        return "free"
    rows = snapshot.grants if snapshot else grants._rows(row.organization_id)
    if meta["product"] == "research":
        for grant in (rows.topics, rows.topics_retry):
            if (grant and str(grant.pk) == request.get("roo_points_ledger_id")
                    and grant.reference_id == grants._reference(row.client_request_id)):
                if grant == rows.topics and rows.topics_released:
                    if rows.topics_retry is not None:
                        return "exhausted"
                    return "rerun_available" if grants.topic_batch_free(row.organization, user) else "released"
                if grant == rows.topics_retry and row.state == "failed":
                    return "exhausted"
                return decision if decision in ("consumed", "exhausted", "release_pending") else "reserved"
        return "pending"
    number, attempt = grants._matching_attempt(rows, request)
    if attempt is None or attempt.reference_id != grants._reference(row.client_request_id):
        return "pending"
    settled = rows.attempt_state(number)
    if settled == "released" and rows.tries >= grants.ATTEMPTS_ALLOWED and rows.returned != attempt:
        return "exhausted"
    return settled


def _state(row, run, article, delivery, issues):
    if article is not None:
        notes = current_notes(article.document)
        images = sum(note["text"] == NO_PICTURE for note in notes)
        checks = len(notes) - images
        if checks:
            issues.append("One place needs a check." if checks == 1 else f"{checks} places need a check.")
        if images:
            issues.append("One picture is missing." if images == 1 else f"{images} pictures are missing.")
        return "partial" if notes else "ready"
    command = row.payload.get(CONTROL) or {}
    if command.get("state") == "stopping":
        return "stopping"
    if run is None:
        if row.state in ("failed", "refund_pending"):
            return "failed"
        if row.state == "cancelled":
            return "stopped"
        if row.state == "pending" and not row.attempts:
            return "queued"
        return "waiting" if row.state in ("pending", "delivering", "awaiting_resolution") else "unavailable"
    research = row.payload[ORDER]["product"] == "research"
    if research and delivery.get("classificationFrozen"):
        return "partial" if delivery["state"] == "partial" else "ready"
    if run.status == "cancelled":
        return "stopped"
    if research:
        if run.status in DELIVERED:
            return "unavailable"
        if run.status in FAILED:
            return "failed"
    elif is_hidden_run(run):
        issues.append("This draft was removed.")
        return "unavailable"
    elif unwritten.closed(run) or run.status == "denied":
        return "failed"
    elif command.get("state") == "delivered":
        issues.append("The draft finished before the stop. We’re checking that it can be opened.")
        return "waiting"
    elif run.status in ("completed", "blocked", "failed"):
        if run.status == "completed":
            issues.append("We’re checking that the saved draft can be opened.")
        return "waiting"
    if run.status in ("queued", "pending", "starting"):
        return "queued"
    if run.status in ("running", "processing", "in_progress"):
        return "working"
    return "unavailable"


def _writing(context, user, config, run, state, *, controls):
    """Use the same queue, timing and attempt limits as the existing founder journey."""
    if state not in ("queued", "working", "waiting") or run.status == "completed":
        return {}
    now = timezone.now()
    doing = progress.confirmed_phase(run)
    facts = writing_facts(run, doing, now=now)
    fields = {key: facts[key] for key in ("queuePosition", "etaSeconds") if facts.get(key)}
    if doing:
        fields["phase"] = doing
    if controls and context.role == "owner":
        offer = article_controls(organization=context.organization, company=context.company, user=user, run=run)
        if offer["canCancel"]:
            fields.update(canStop=True, stopConsequence=offer["cancelCopy"]["body"])
            if offer["cancelOutcome"]["freeArticle"] and grants.writing_started(run):
                fields["stopConsequence"] = "Writing has started. Stopping now uses your free article."
            fields["canSwitch"] = bool(
                reviewed_start_enabled("switch")
                and getattr(settings, "ARTICLES_FIRST_ARTICLE_CARD_ENABLED", False)
                and facts["slow"] and grants.original_entitled_request(run.run_request)
                and grants.next_attempt_admissible(context.organization, user, run, config=config, now=now)
            )
    return fields


def _receipt(context, user, row, config, *, snapshot=None):
    from .reviewed_orders import _owned
    meta = _owned(row, context, user)
    request = row.payload["request"]
    quote = meta["quote"]
    run = _resolve_run(context, row, snapshot=snapshot)
    command = row.payload.get(CONTROL) or {}
    article_order = meta["product"] == "article"
    article = None
    if run and article_order and request.get("saved_article") is True:
        # Exactly the queryset used by the editor, including deleted and superseded exclusions.
        article = (snapshot.articles.get(run.pk) if snapshot else
                   publishing.of(context.organization).defer(None).filter(run_id=run.pk).first())
    result = (run.result or {}) if run else {}
    delivery = (result.get(DELIVERY_KEY) or {}).get("delivery") or {}
    issues = []
    state = _state(row, run, article, delivery, issues)
    settlement = _payment(row, run, state, user, snapshot)
    if meta.get("original_request_id") and state == "failed":
        issues.append("The original stopped. The replacement failed. Review the price before starting a new draft.")
    if command.get("state") == "failed":
        issues.append("The original stopped. The replacement could not start.")
    elif command.get("state") == "replaced":
        issues.append("The original stopped. Check the replacement for its progress.")
    elif command.get("state") == "stopped" and command.get("action") == "switch":
        state = "waiting"
        issues.append("The original stopped. We’re checking the replacement.")
    when = article.updated_at if article else (run.last_event_emitted_at or run.updated_at) if run else row.updated_at
    title = (article.document["title"] if article else request.get("topic") or request.get("custom_topic_title")
             or request.get("custom_topic_keyword") or request.get("content_island_name") or "Article ideas")
    response = {
        "clientRequestId": meta["client_request_id"], "briefId": meta["brief_id"], "revision": meta["revision"],
        "product": meta["product"], "runId": run.run_id if run else None, "state": state, "title": title,
        "updatedAt": when.isoformat(), "price": quote["price"], "payerLabel": quote["payerLabel"],
        "settlement": settlement, "articleId": str(article.pk) if article else None,
        "articleRevision": article.number if article else None, "canStop": False, "canSwitch": False,
        "issues": issues, "refundPending": quote["price"] if settlement == "refund_pending" else 0,
        "refunded": quote["price"] if settlement == "refunded" else 0, "qualifying": delivery.get("qualifying"),
        "requested": request.get("requested_topic_count") if not article_order else None, "stopConsequence": None,
    }
    if run and article_order and not article:
        response.update(_writing(context, user, config, run, state, controls=not command))
    return response


def receipt(context, user, outbox):
    """Return one private request receipt. Receipt access outlives quote expiry and brief deletion."""
    with locked_briefs(context, user) as scope:
        current = scope._context
        row = _scope(current, user).filter(pk=outbox.pk).first()
        if not row:
            raise BriefError(404, "request_not_found", "This request is unavailable.")
        return _receipt(current, user, row, scope._config)


def control(context, user, outbox, action, replacement, client_request_id):
    """Apply a deliberate Stop or a confirmed slow-free replacement."""
    from .reviewed_controls import control_order
    return control_order(context, user, outbox, action, replacement, client_request_id)


def reconcile_reviewed_orders(*, limit):
    """Run from the existing outbox sweep. No user-facing read performs recovery writes."""
    from .reviewed_controls import retry_controls
    for task in (retry_research_settlements, retry_controls):
        try:
            task(limit)
        except Exception:
            logger.warning("reviewed_recovery_pending task=%s", task.__name__)
