"""Retry charged content starts with the same request identity, then refund."""
import re
from datetime import timedelta
from types import SimpleNamespace

from django.db import transaction
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from .dispatch_models import ContentFactoryDispatchOutbox
from .website_contract import WebsiteAuthorityError, evidence_digest, sanitized_evidence

MAX_ATTEMPTS = 5
_SECRET = re.compile(
    r"(?i)(?:\bBearer\s+\S+|\bsk[-_][A-Za-z0-9_-]{8,}"
    r"|\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_-]{8,}"
    r"|\b(?:api[_-]?key|token|password|secret)\s*[:=]\s*\S+)"
)


def safe_text(value, limit):
    """One bounded line of what the writer said, without anything that looks like a key."""
    if not isinstance(value, str):
        return ""
    flattened = " ".join(value.split())
    return _SECRET.sub("[redacted]", flattened)[:limit]


def retry_delay(attempt):
    """Bound retries to the one, two, five and ten minute delivery ladder."""
    return (60, 120, 300, 600)[min(max(1, attempt) - 1, 3)]


def dispatch_outcome(status_code, body, *, known_key_outcome="unknown"):
    """Distinguish explicit refusal from an ambiguous HTTP delivery outcome."""
    if status_code in {200, 201, 202} and isinstance(body, dict) and (body.get("run_id") or body.get("runId")):
        return "delivered", False
    if status_code in {400, 401, 403, 409, 410, 422} and (
            known_key_outcome in {"not_received", "received_not_started"} or isinstance(body, dict) and body.get("code") == "dispatch_rejected"):
        return "failed", False
    return "pending", True


def exhausted_dispatch_outcome(key_outcome):
    """An exhausted POST budget does not prove that the worker owns no run."""
    return {"started": "delivered", "not_received": "failed", "received_not_started": "failed", "rejected": "failed"}.get(key_outcome, "awaiting_resolution")


def dispatch_failure_details(outcome, payload):
    """Name the proven no-work outcome and the caller's actual billing action."""
    ending = "Any Roo points charged are being refunded — try again when ready."
    if outcome == "not_received":
        return "dispatch_child_missing", (
            "Content Factory did not receive this request (confirmed by dispatch-key lookup). "
            + ending)
    if outcome == "received_not_started":
        reason = safe_text(payload.get("error"), 240) or "work could not start"
        return "received_not_started", (
            f"Content Factory received this request but couldn't start it ({reason}). "
            + ending)
    if outcome == "rejected":
        return "dispatch_rejected", (
            "The article start was rejected before entering the queue. "
            + ending)
    raise ValueError("A dispatch failure requires a confirmed no-work outcome.")


def reserve_dispatch(*, organization, payload, endpoint="article", workflow="article_generation", billing_user_id=None, actor_id=""):
    """Write this row inside the transaction that creates its Roo spend."""
    from .service_capabilities import require_writable
    require_writable()
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Article dispatch and its Roo charge must share a transaction.")
    key = str(payload.get("client_request_id") or "")
    if not key or len(key) > 255:
        raise ValueError("A bounded article request identity is required.")
    from .p2_foundation import stamp_run_request, P2_BACKEND_REQUEST_KEYS
    stamp_run_request(payload, organization=organization)
    saved = sanitized_evidence(payload)
    identity = {key: value for key, value in saved.items() if not key.startswith("roo_points_") and key not in {"dispatch_outbox_reserved", "roo_points_gate", *P2_BACKEND_REQUEST_KEYS}}
    envelope = {"request": saved, "endpoint": endpoint, "workflow": workflow,
        "billing_user_id": str(billing_user_id or ""), "actor_id": actor_id,
        "request_digest": evidence_digest(identity)}
    row, created = ContentFactoryDispatchOutbox.objects.get_or_create(client_request_id=key,
        defaults={"organization": organization, "payload": envelope})
    if row.organization_id != organization.pk or row.payload.get("request_digest") != envelope["request_digest"]:
        raise WebsiteAuthorityError("dispatch_key_conflict", "That article request identity has different inputs.")
    if not created and row.state in {"failed", "cancelled"}:
        raise WebsiteAuthorityError("dispatch_already_refunded", "That article start was refunded. Start a fresh article request.")
    from .paid_article_commands import bind_dispatch
    bind_dispatch(row, created=created)
    return row


def mark_dispatch_delivered(client_request_id, run_id):
    """Record a synchronous delivery without creating a duplicate scheduler run."""
    return ContentFactoryDispatchOutbox.objects.filter(client_request_id=client_request_id,
        state__in=["pending", "delivering"]).update(state="delivered", run_id=run_id, last_error="", updated_at=timezone.now())


def _research_dispatch(row):
    """Identify the supported discovery contract without an article authority bypass."""
    return (row.payload.get("endpoint"), row.payload.get("workflow")) in {
        ("discovery", "auto_discovery"), ("island-research", "island_refresh"),
    }


def refund_dispatch(row, *, reason):
    """The original spend identity makes retries of refund safe."""
    request = row.payload.get("request", {})
    from django.contrib.auth import get_user_model
    from integrations.services.article_generation import (
        refund_content_factory_request_for_user, refund_content_factory_topic_generation_for_user,
    )
    from .first_article_entitlement import entitled_request, release_entitlement_for_request, release_topic_batch
    # A free first article or topic batch has cost 0 and no payer to credit.
    # A proven no-work dispatch gives the free attempt back instead.
    if entitled_request(request) and _research_dispatch(row):
        release_topic_batch(client_request_id=row.client_request_id, organization=row.organization_id)
    elif entitled_request(request):
        release_entitlement_for_request(organization=row.organization_id, request=request, reason=reason)
    payer_id = row.payload.get("billing_user_id")
    if not payer_id or not row.payload.get("request", {}).get("roo_points_cost"):
        return
    payer = get_user_model().objects.get(pk=payer_id)
    refund = refund_content_factory_topic_generation_for_user if _research_dispatch(row) else refund_content_factory_request_for_user
    refund(user=payer, actor_id=row.payload.get("actor_id") or "",
        article_request=row.payload["request"], resolved_domain=row.organization.domain, reason=reason)


def _superseded_rule(row, request):
    """Plan B9: how a delayed start treats a profile re-saved after the press.

    The press is the owner's admission. When the same customer profile was only
    re-saved as a newer approved version, the delayed start carries the brief
    to that version (only approved entries; never a draft, a retired entry or a
    changed offer), because the worker admits a new run against today's
    catalogue. A request with a provisional local run holding the original brief
    keeps its approved snapshot: its stored brief is part of that run's identity
    and cannot change.
    """
    from workflow_runs.models import ContentFactoryRun
    from .editorial_catalog import SUPERSEDED_KEEP, SUPERSEDED_UPGRADE
    if ContentFactoryRun.objects.filter(run_id=row.client_request_id).exists():
        return SUPERSEDED_KEEP
    return SUPERSEDED_UPGRADE


def _stopped(row):
    """Whether the run of this order was stopped before the worker had confirmed the order. It is not sent any more then.
    The worker is only asked whether it has it, so that it can be told."""
    from workflow_runs.models import ContentFactoryRun
    return ContentFactoryRun.objects.filter(run_request__client_request_id=row.client_request_id, status="cancelled").exists()


def _deliver(row):
    from .service_capabilities import require_writable
    require_writable()
    from integrations import http_client
    from .vibe_marketing_views import _content_factory_remote_config, _content_factory_headers, _lookup_content_factory_dispatch_by_key, _refresh_article_editorial_payload
    from .portable_drafts import original_portable_run
    request = dict(row.payload["request"])
    remote = _content_factory_remote_config()
    if not remote["enabled"]:
        return "pending", "dispatch_worker_unavailable", ""
    # The previous POST may already own a run. Identity lookup precedes both
    # new policy checks and re-dispatch so no second child is created.
    known, existing = _lookup_content_factory_dispatch_by_key(remote, row.client_request_id)
    reviewed = "reviewed_order_v1" in row.payload
    if reviewed:
        from .reviewed_dispatch import callback_delivery, matches
        if not matches(row, existing):
            return "awaiting_resolution", "reviewed_identity_unconfirmed", ""
        callback = callback_delivery(row, known, existing)
        if callback:
            return callback
    if "research_http_command_v1" in row.payload:
        from .research_http_commands import receipt_matches
        if not receipt_matches(row.organization, row.payload["endpoint"], row.payload["workflow"], request, existing):
            return "awaiting_resolution", "research_identity_unconfirmed", ""
        if known == "unknown":
            return "pending", "dispatch_outcome_unconfirmed", ""
    if known == "started":
        return _accept_delivery(row, request, existing, recovered=True)
    if known == "rejected":
        return "failed", "dispatch_rejected", ""
    from django.contrib.auth import get_user_model
    if reviewed:
        from .reviewed_dispatch import recheck
        if known == "unknown" and (row.attempts > 1 or existing.get("key_status") == "claimed"):
            return "pending", "dispatch_outcome_unconfirmed", ""
        recheck(row)
    elif _research_dispatch(row):
        # Discovery needs only the current owning founder/domain, plus the
        # selected approved audience when one was requested. It never inherits
        # repository permissions or grants editorial/publication approval.
        from founder_tools.membership import companies_for_user
        from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
        from .editorial_catalog import discovery_audience_context
        from .vibe_marketing_views import _get_config
        requester = get_user_model().objects.get(pk=request["roo_points_requested_by_user_id"], is_active=True)
        current_startup = companies_for_user(requester).filter(
            Q(membership_policy=VibeRaisingCompany.SHARED_ACCESS) | Q(profile__role=VibeRaisingProfile.ROLE_FOUNDER),
            pk=request.get("mcp_company_id"), organization=row.organization,
        )
        if request.get("domain") != row.organization.domain or not current_startup.exists():
            raise WebsiteAuthorityError("research_owner_changed", "The original research startup is no longer available.")
        try:
            config = _get_config(row.organization)
            if "research_http_command_v1" in row.payload:
                from .research_workspace import require_research_admission, research_cutoff
                require_research_admission(config, row.organization, row.client_request_id)
                cutoff = research_cutoff(config)
                if cutoff and row.created_at < cutoff:
                    raise WebsiteAuthorityError("research_scope_invalid", "Start a new search after the reset.")
            audience = discovery_audience_context(config.pillar_strategy, request)
        except ValueError as exc:
            raise WebsiteAuthorityError("research_audience_changed", "The approved research audience changed.") from exc
        if audience != request.get("research_audience"):
            raise WebsiteAuthorityError("research_audience_changed", "The approved research audience changed.")
    elif not original_portable_run(SimpleNamespace(run_request=request)):
        # Asked for the older website setup. Nothing starts that way any more: without a run its points go back.
        return _resolve_exhausted_dispatch(row)
    else:
        policy_error = _refresh_article_editorial_payload(organization=row.organization, payload=request,
                                                          superseded=_superseded_rule(row, request))
        if policy_error is not None:
            return "pending", str(policy_error.data.get("code") or "editorial_policy_recheck_required")[:100], ""
        from integrations.services.article_generation import require_article_activation
        requester = get_user_model().objects.get(pk=request["roo_points_requested_by_user_id"], is_active=True)
        require_article_activation(domain=row.organization.domain, actor_id=row.payload.get("actor_id") or "",
            user=requester, article_request=request, started=True)
    http_client.require_unlocked_remote_call()
    from .run_queue_position import with_interactive_queue_class
    response = http_client.post(f"{remote['base_url']}/api/runs/{row.payload['endpoint']}",
        headers=_content_factory_headers(), json=with_interactive_queue_class(request), timeout=(3, 30))
    try:
        body = response.json()
    except (ValueError, AttributeError):
        body = {}
    state, _ = dispatch_outcome(response.status_code, body, known_key_outcome=known)
    run_id = str(body.get("run_id") or body.get("runId") or "") if isinstance(body, dict) else ""
    if state == "delivered":
        return _accept_delivery(row, request, body)
    if (reviewed or "research_http_command_v1" in row.payload) and state == "failed":
        # A transport refusal can race a previously accepted POST. Only the
        # authoritative dispatch key may prove no worker owns the reservation.
        return _resolve_exhausted_dispatch(row, just_sent=True)
    code = str(body.get("code") or "dispatch_unconfirmed")[:100] if isinstance(body, dict) else "dispatch_unconfirmed"
    return state, code, run_id


def _accept_delivery(row, request, body, *, recovered=False):
    if "reviewed_order_v1" in row.payload:
        from .reviewed_dispatch import accept
        return accept(row, body, recovered=recovered)
    if "research_http_command_v1" in row.payload:
        from .research_http_commands import receipt_matches
        if not receipt_matches(row.organization, row.payload["endpoint"], row.payload["workflow"], request, body):
            return "awaiting_resolution", "research_identity_unconfirmed", ""
    from .vibe_marketing_views import _create_local_run
    from .dispatch_binding import bind_dispatch_token_run
    run_id = str(body.get("run_id") or body.get("runId") or "")
    bind_dispatch_token_run(client_request_id=row.client_request_id, remote_run_id=run_id)
    run = _create_local_run(workflow=row.payload["workflow"], domain=row.organization.domain,
        actor_id=row.payload.get("actor_id") or "", payload=request,
        remote_data={**body, "dispatch_recovered_by_key": recovered})
    if run.status == "cancelled":
        return "failed", "run_cancelled", run_id
    return "delivered", "", run_id


def _resolve_exhausted_dispatch(row, *, just_sent=False):
    """Keep read-only reconciliation alive after the bounded POST budget ends."""
    from .vibe_marketing_views import _content_factory_remote_config, _lookup_content_factory_dispatch_by_key
    remote = _content_factory_remote_config()
    if not remote["enabled"]:
        return "awaiting_resolution", "dispatch_outcome_unconfirmed", ""
    known, body = _lookup_content_factory_dispatch_by_key(remote, row.client_request_id)
    if "reviewed_order_v1" in row.payload:
        from .reviewed_dispatch import callback_delivery, matches
        if not matches(row, body):
            return "awaiting_resolution", "reviewed_identity_unconfirmed", ""
        callback = callback_delivery(row, known, body)
        if callback:
            return callback
    if "research_http_command_v1" in row.payload:
        from .research_http_commands import receipt_matches
        if not receipt_matches(row.organization, row.payload["endpoint"], row.payload["workflow"],
                               row.payload["request"], body):
            return "awaiting_resolution", "research_identity_unconfirmed", ""
    # Even an authoritative absence can race the POST just attempted.
    if (just_sent and known == "not_received"
            and ("reviewed_order_v1" in row.payload or "research_http_command_v1" in row.payload)):
        return "awaiting_resolution", "dispatch_outcome_unconfirmed", ""
    state = exhausted_dispatch_outcome(known)
    if state == "delivered":
        return _accept_delivery(row, dict(row.payload["request"]), body, recovered=True)
    return state, {"not_received": "dispatch_never_received", "received_not_started": "received_not_started",
        "rejected": "dispatch_rejected"}.get(known, "dispatch_outcome_unconfirmed"), ""


def process_dispatch_outbox(*, limit=20, now=None, only_id=None):
    """Deliver due entries without holding billing or authority locks across HTTP."""
    now = now or timezone.now()
    due = ContentFactoryDispatchOutbox.objects.filter(state__in=["pending", "delivering", "refund_pending", "awaiting_resolution"],
        next_attempt_at__lte=now).order_by("next_attempt_at")
    if only_id is not None:
        due = due.filter(pk=only_id)
    from .service_capabilities import writable
    if not writable():
        # Existing owed local refunds still settle; unavailable transports never
        # claim/increment a queued generation delivery or consume its attempt.
        due = due.filter(state="refund_pending")
    result = {"status": "completed", "processed": 0, "delivered": 0, "pending": 0, "failed": 0}
    for identifier in list(due.values_list("pk", flat=True)[:max(1, min(limit, 100))]):
        with transaction.atomic():
            row = ContentFactoryDispatchOutbox.objects.select_for_update().select_related("organization").get(pk=identifier)
            if row.state not in {"pending", "delivering", "refund_pending", "awaiting_resolution"} or row.next_attempt_at > now:
                continue
            refund_only = row.state == "refund_pending"
            resolution_only = row.state == "awaiting_resolution"
            row.state = "delivering" if not refund_only else "refund_pending"
            if not refund_only and not resolution_only:
                row.attempts += 1
            row.next_attempt_at = now + timedelta(seconds=120 if getattr(settings, "ARTICLES_DISPATCH_RELIABILITY_ENABLED", False) else 300)
            row.save(update_fields=["state", "attempts", "next_attempt_at", "updated_at"])
            claimed_at = row.updated_at
        result["processed"] += 1
        state, code, run_id = "failed" if refund_only else "pending", row.last_error, ""
        if not refund_only:
            try:
                stopped = _stopped(row)
                state, code, run_id = _resolve_exhausted_dispatch(row) if resolution_only or stopped else _deliver(row)
                if stopped and state == "awaiting_resolution":
                    state = "pending"
            except WebsiteAuthorityError as exc:
                # Consent can disappear after an earlier ambiguous POST. Only
                # key evidence may release that charge; authority denial alone
                # cannot establish that no worker accepted it.
                state, code = "pending", exc.code
                try:
                    observed_state, observed_code, run_id = _resolve_exhausted_dispatch(row)
                    if observed_state != "awaiting_resolution":
                        state, code = observed_state, observed_code
                except Exception:
                    pass
            except Exception:
                state, code = "pending", "dispatch_transport_unavailable"
            if state == "pending" and row.attempts >= MAX_ATTEMPTS:
                try:
                    state, code, run_id = _resolve_exhausted_dispatch(row, just_sent=True)
                except Exception:
                    state, code = "awaiting_resolution", "dispatch_outcome_unconfirmed"
        if state == "failed":
            try:
                if "reviewed_order_v1" in row.payload:
                    from .reviewed_dispatch import fail_unstarted
                    state = fail_unstarted(row, reason=code)
                else:
                    refund_dispatch(row, reason=code)
            except Exception:
                state = "refund_pending"
        delay = 900 if state == "awaiting_resolution" else retry_delay(row.attempts)
        if state == "pending" and "reviewed_order_v1" in row.payload:
            from .vibe_marketing_views import CONTENT_FACTORY_DISPATCH_ABSENT_GRACE_SECONDS
            delay = max(delay, CONTENT_FACTORY_DISPATCH_ABSENT_GRACE_SECONDS)
        applied = ContentFactoryDispatchOutbox.objects.filter(pk=row.pk, updated_at=claimed_at,
            state__in=["delivering", "refund_pending"]).update(state=state, run_id=run_id or row.run_id,
                last_error=code, next_attempt_at=now + timedelta(seconds=delay), updated_at=timezone.now())
        result[state if applied and state in result else "pending"] += 1
        if applied and state == "delivered" and "reviewed_order_v1" in row.payload and _research_dispatch(row):
            from .reviewed_lifecycle import settle_reviewed_research
            from workflow_runs.models import ContentFactoryRun
            run = ContentFactoryRun.objects.filter(run_id=run_id, organization=row.organization).first()
            if run:
                settle_reviewed_research(run)
    if only_id is None:
        from .reviewed_lifecycle import reconcile_reviewed_orders
        reconcile_reviewed_orders(limit=limit)
    return result
