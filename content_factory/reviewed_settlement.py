"""Settlement of explicitly reviewed manual searches. The outbox, never a worker, names the purchase."""
from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from organizations.models import Organization
from roo.models import Ledger
from workflow_runs.models import ContentFactoryRun

from . import first_article_entitlement as grants
from .dispatch_models import ContentFactoryDispatchOutbox
from .research_delivery import DELIVERY_KEY, POLICY, settlement_action
from .research_history import DELIVERED, freeze_delivery

logger = logging.getLogger(__name__)
ORDER = "reviewed_order_v1"
SETTLEMENT = "reviewed_settlement_v1"
FAILED = ("failed", "blocked", "denied")
PENDING = ("refund_pending", "release_pending")


def _mapping(value):
    return value if isinstance(value, dict) else {}


def original_spend(row, *, spends=None):
    """Find the exact payer, amount, operation, and ledger stamp from admission, even after repricing."""
    from .billing_lineage import ARTICLE_CHARGE_PREFIX, TOPIC_CHARGE_PREFIX, _ledger_id, _matches_charge
    meta = row.payload[ORDER]
    price = meta["quote"]["price"]
    request = row.payload["request"]
    stamp = str(request.get("roo_points_ledger_id") or "")
    payer = str(row.payload.get("billing_user_id") or "")
    if (not _ledger_id(stamp) or not _ledger_id(payer) or type(price) is not int or price <= 0
            or price != request.get("roo_points_cost") or request.get("client_request_id") != row.client_request_id):
        return None
    prefix = TOPIC_CHARGE_PREFIX if meta["product"] == "research" else ARTICLE_CHARGE_PREFIX
    spend = (Ledger.objects.select_related("user").filter(pk=stamp).first()
             if spends is None else spends.get(_ledger_id(stamp)))
    if not spend or str(spend.user_id) != payer or spend.delta_microroo != -price * 1_000_000:
        return None
    return spend if _matches_charge(spend, request, prefix=prefix, key=row.client_request_id) else None


def _returns(pk, source, user, amount):
    return Ledger.objects.filter(
        refund_of_id=pk, kind="REFUND", source=source, user_id=user, delta_microroo=-amount,
    )


def returned(spend):
    """Only a full posted return against this spend counts, regardless of callback metadata."""
    return spend is not None and _returns(spend.pk, spend.source, spend.user_id, spend.delta_microroo).exists()


def read_spends(rows):
    """Load a read-only snapshot for the workspace. Settlement always reads the current ledger."""
    from django.db.models import Exists, OuterRef
    from .billing_lineage import _ledger_id
    stamps = {_ledger_id(row.payload["request"].get("roo_points_ledger_id"))
              for row in rows if row.payload[ORDER]["quote"]["price"]}
    credits = _returns(OuterRef("pk"), OuterRef("source"), OuterRef("user_id"), OuterRef("delta_microroo"))
    return Ledger.objects.filter(pk__in=stamps).annotate(credited=Exists(credits)).in_bulk()


def _attempt(row):
    """Resolve a free grant against the original request, never against the latest attempt."""
    request, meta = row.payload["request"], row.payload[ORDER]
    if not grants.entitled_request(request) or meta["quote"]["price"] != 0:
        return None
    rows = grants._rows(row.organization_id)
    for number, grant in enumerate((rows.topics, rows.topics_retry), 1):
        if (grant and str(grant.pk) == str(request.get("roo_points_ledger_id"))
                and grant.reference_id == grants._reference(row.client_request_id)
                and grant.user_id == meta["user_id"]):
            return number
    return None


def _bound(row, run):
    from .island_research import topic_research_by_founder
    from .reviewed_inputs import digest
    request = _mapping(run.run_request)
    if (row is None or row.state != "delivered" or row.run_id != run.run_id
            or row.client_request_id == run.run_id or run.organization_id != row.organization_id
            or run.domain != row.organization.domain or not topic_research_by_founder(run)
            or request.get("daily_topic_policy") or request.get("dispatch_pending_resolution")
            or request.get("island_research_brief") or request.get("settlement_policy") != POLICY):
        return False
    accepted = _mapping(row.payload.get("request"))
    meta = _mapping(row.payload.get(ORDER))
    fields = ("settlement_policy", "client_request_id", "reviewed_research", "requested_topic_count",
              "content_island_slug", "custom_topic_keyword", "preferred_audience_id",
              "roo_points_ledger_id", "roo_points_cost", "roo_points_entitlement")
    return (meta.get("product") == "research" and row.payload.get("endpoint") == "discovery"
            and isinstance(meta.get("scope"), dict) and meta.get("user_id") is not None
            and meta.get("request_hash") == digest(accepted)
            and str(meta["user_id"]) == str(row.payload.get("billing_user_id"))
            and request.get("roo_points_requested_by_user_id") == meta["user_id"]
            and row.client_request_id == request.get("client_request_id")
            and all(request.get(key) == accepted.get(key) for key in fields))


def _decision(row, run):
    """A frozen delivery wins over contradictory late state. Never infer an empty result from an absent one."""
    prior = _mapping(run.result.get(SETTLEMENT))
    if prior:
        return prior.get("state", "pending")
    failed = run.status in FAILED and DELIVERY_KEY not in run.result
    if not failed and run.status not in DELIVERED and DELIVERY_KEY not in run.result:
        return "pending"
    snapshot = {} if failed else freeze_delivery(run, scope=row.payload[ORDER]["scope"])
    if not failed:
        if snapshot.get("runId") != run.run_id or settlement_action(snapshot.get("delivery")) == "pending":
            return "pending"
        run.result = {**run.result, DELIVERY_KEY: snapshot}
    request = row.payload["request"]
    if grants.entitled_request(request):
        attempt = _attempt(row)
        if not attempt:
            return "pending"
        if failed:
            return "release_pending" if attempt == 1 else "exhausted"
        decision = settlement_action(snapshot["delivery"], free_attempt=attempt)
        return "release_pending" if decision == "rerun_available" else decision
    if row.payload[ORDER]["quote"]["price"] == 0 and request.get("roo_points_billing_status") == "free":
        return "free"
    if not original_spend(row):
        return "pending"
    return "refund_pending" if failed else settlement_action(snapshot["delivery"])


def _return(row, run, decision):
    from integrations.services.article_generation import refund_content_factory_topic_generation_for_user

    if decision == "release_pending" and _attempt(row) == 1:
        grants.release_topic_batch(client_request_id=row.client_request_id, organization=row.organization_id)
        if grants._rows(row.organization_id).topics_released:
            return "rerun_available"
    elif decision == "refund_pending":
        spend = original_spend(row)
        if spend and spend.user_id:
            if not returned(spend):
                refund_content_factory_topic_generation_for_user(
                    user=spend.user, actor_id=spend.created_by_slack_id or "",
                    article_request={"client_request_id": row.client_request_id},
                    resolved_domain=run.domain, reason="No new usable topic with search evidence.",
                )
            if returned(spend):
                return "refunded"
    return decision


def settle_reviewed_research(run):
    """Classify a bound callback once and return the confirmed amount. Safe after disabling new orders."""
    request = _mapping(run.run_request)
    key = request.get("client_request_id")
    if (not key or not run.organization_id or key == run.run_id or request.get("settlement_policy") != POLICY
            or request.get("dispatch_pending_resolution") or run.workflow != "auto_discovery"):
        return 0
    with transaction.atomic():
        # The same lock order as admission. The no-key lock still permits a concurrent FK insertion.
        org = Organization.objects.select_for_update(no_key=True).filter(pk=run.organization_id).first()
        if org is None:
            return 0
        row = ContentFactoryDispatchOutbox.objects.select_for_update().filter(
            client_request_id=key, run_id=run.run_id, organization=org, state="delivered").first()
        if row is None:
            return 0
        row.organization = org
        current = ContentFactoryRun.objects.select_for_update().filter(
            pk=run.pk, organization=org, run_id=run.run_id).first()
        if current is None or not _bound(row, current) or not isinstance(current.result, dict):
            return 0
        try:
            decision = _decision(row, current)
        except (ValueError, TypeError, KeyError):
            logger.warning("reviewed_research_scope_unresolved run_pk=%s", run.pk)
            return 0
        if decision == "pending":
            return 0
        if decision in PENDING:
            try:
                # Preserve the frozen delivery even if the ledger is not ready. The sweep will retry.
                with transaction.atomic():
                    decision = _return(row, current, decision)
            except Exception:
                logger.warning("reviewed_research_return_pending run_pk=%s", run.pk)
        if _mapping(current.result.get(SETTLEMENT)).get("state") != decision:
            current.result = {**current.result, SETTLEMENT: {"state": decision, "at": timezone.now().isoformat()}}
            current.save(update_fields=["result", "updated_at"])
        run.result = current.result
        return row.payload[ORDER]["quote"]["price"] if decision == "refunded" and returned(original_spend(row)) else 0


def retry_research_settlements(limit):
    """Recover a committed worker snapshot after interruption, including a ledger failure."""
    from django.db.models import F, Q

    confirmed = ContentFactoryDispatchOutbox.objects.filter(
        state="delivered", payload__reviewed_order_v1__product="research",
    ).values("run_id")
    candidates = ContentFactoryRun.objects.filter(
        workflow="auto_discovery", run_request__settlement_policy=POLICY, run_id__in=confirmed,
        status__in=(*FAILED, *DELIVERED),
    ).filter(Q(result__reviewed_settlement_v1__isnull=True) | Q(result__reviewed_settlement_v1__state__in=PENDING))
    # Give each unresolved result a turn. Nulls first on both PostgreSQL and SQLite.
    for run in candidates.order_by(F("reconciled_at").asc(nulls_first=True), "pk")[:limit]:
        try:
            settle_reviewed_research(run)
        except Exception:
            logger.warning("reviewed_research_unresolved run_pk=%s", run.pk)
        ContentFactoryRun.objects.filter(pk=run.pk).update(reconciled_at=timezone.now())
