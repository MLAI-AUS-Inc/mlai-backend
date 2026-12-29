"""Scope unversioned topic and new-theme HTTP retries without changing MCP or settlement."""
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework.response import Response

from .article_briefs import BriefError
from .article_briefs_store import locked_briefs
from .dispatch_models import ContentFactoryDispatchOutbox
from .reviewed_inputs import digest
from .website_contract import WebsiteAuthorityError

KEY = "research_http_command_v1"


def _conflict():
    return None, None, Response({"code": "operation_conflict",
                                 "detail": "Check the original research request before trying again."}, status=409)


def _match(context, actor, key, proof):
    from workflow_runs.models import ContentFactoryRun
    rows = list(ContentFactoryDispatchOutbox.objects.filter(
        Q(client_request_id=key) | Q(payload__research_http_command_v1__identity=proof["identity"]),
        organization=context.organization)[:2])
    if not rows:
        # A historical job or charge without the authenticated command body
        # cannot be adopted by a new request, even one naming the same nonce.
        from roo.models import Ledger
        from .first_article_entitlement import REFERENCE_TYPE, _reference
        if (ContentFactoryRun.objects.filter(run_request__client_request_id=key).exists()
                or Ledger.objects.filter(reference_type__in=["CONTENT_FACTORY", REFERENCE_TYPE],
                                         reference_id=_reference(key)).exists()):
            return _conflict()
        return None
    row = rows[0]
    saved = row.payload.get("request", {})
    if (len(rows) != 1 or row.client_request_id != key or row.payload.get(KEY) != proof
            or str(saved.get("mcp_company_id")) != str(context.company.pk)
            or saved.get("roo_points_requested_by_user_id") != actor.pk
            or saved.get("client_request_id") != key or row.payload.get("billing_user_id") != str(actor.pk)):
        return _conflict()
    runs = list(ContentFactoryRun.objects.filter(organization=context.organization, run_request__client_request_id=key)[:2])
    run = runs[0] if runs else None
    if len(runs) > 1 or row.run_id and (not run or run.run_id != row.run_id):
        return _conflict()
    identifier = row.run_id or (run.run_id if run else key)
    state = run.status if run else "queued"
    if row.state in {"refund_pending", "failed", "cancelled"}:
        state = "failed"
    return None, None, Response({"runId": identifier, "run_id": identifier, "status": state}, status=202)


def admit_http(request, context, payload, key, *, charge):
    """Claim the caller's nonce before re-evaluating a price or attempting another spend."""
    actor = request.user
    data = request.data
    nonce = data.get("clientRequestId", data.get("client_request_id", key))
    if "clientRequestId" in data and "client_request_id" in data and nonce != data["client_request_id"]:
        return _conflict()
    product = "island-research" if payload.get("island_research_brief") else "discovery"
    enabled = settings.MY_STARTUP_REVIEWED_ORDERS_ENABLED
    try:
        proof = {"identity": digest([str(context.company.pk), actor.pk, product, nonce]),
                 "body": digest(data), "endpoint": product}
        if not enabled and not ContentFactoryDispatchOutbox.objects.filter(
            organization=context.organization, payload__research_http_command_v1__identity=proof["identity"],
        ).exists():
            return charge(None)
        with locked_briefs(context, actor, write=True) as session:
            if session._context.role != "owner":
                return None, None, Response({"detail": "Ask a founder to start this search."}, status=403)
            replay = _match(session._context, actor, key, proof)
            if replay is not None:
                return replay
            for field in ("requestedTopicCount", "requested_topic_count"):
                if field in data and (type(data[field]) is not int or not 1 <= data[field] <= 8
                                      or data[field] != payload["requested_topic_count"]):
                    return None, None, Response({"detail": "Choose between 1 and 8 topics."}, status=400)
            return charge(proof)
    except BriefError as exc:
        return None, None, Response(exc.payload, status=exc.status)
    except WebsiteAuthorityError:
        return _conflict()


def bind_receipt(row, proof):
    """Give the existing synchronous POST a lease before a scheduler may retry."""
    row.payload = {**row.payload, KEY: proof}
    row.next_attempt_at = timezone.now() + timedelta(minutes=2)
    row.save(update_fields=["payload", "next_attempt_at", "updated_at"])


def receipt_matches(organization, endpoint, workflow, payload, response):
    """A contradictory acknowledgement of a durable HTTP search cannot name its run."""
    if (not payload.get("dispatch_outbox_reserved") or payload.get("mcp_request_hash")
            or not payload.get("mcp_company_id") or endpoint not in ("discovery", "island-research")):
        return True
    from workflow_runs.models import ContentFactoryRun
    key = payload["client_request_id"]
    expected = {"client_request_id": key, "domain": organization.domain,
                "workflow": workflow, "endpoint": endpoint}
    echo = response.get("run_request", {})
    if not isinstance(echo, dict) or any(source.get(field) is not None and source[field] != value
            for field, value in expected.items() for source in (response, echo)):
        return False
    ids = [response[field] for field in ("run_id", "runId", "job_id", "task_id") if response.get(field)]
    if not ids:
        return True
    run_id = ids[0]
    if (not isinstance(run_id, str) or run_id.strip() != run_id or len(run_id) > 100 or run_id == key
            or any(other != run_id for other in ids)):
        return False
    run = ContentFactoryRun.objects.filter(run_id=run_id).first()
    return (run is None or run.organization_id == organization.pk and run.domain == organization.domain
            and run.workflow == workflow and (run.run_request or {}).get("client_request_id") == key)
