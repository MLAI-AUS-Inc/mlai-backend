"""Effect-boundary checks and receipt binding for the reviewed outbox."""
from django.contrib.auth import get_user_model
from django.db import transaction

from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from founder_tools.services import FounderCompanyContext, founder_actor_id_for_user
from workflow_runs.models import ContentFactoryRun

from . import first_article_entitlement as grants
from .article_briefs import BriefError
from .article_briefs_store import locked_briefs
from .reviewed_orders import ORDER, _confirmed_article, _owned, _payer, digest
from .reviewed_settlement import original_spend, returned
from .website_contract import WebsiteAuthorityError


def _denied():
    return WebsiteAuthorityError("dispatch_rejected", "Review the original order before trying again.")


def _payment_active(row):
    request = row.payload["request"]
    meta = row.payload[ORDER]
    if meta["quote"]["price"]:
        charge = original_spend(row)
        return bool(charge and not returned(charge))
    if not grants.entitled_request(request):
        return request.get("roo_points_billing_status") == "free" and meta["product"] == "research"
    ledger = grants._rows(row.organization_id)
    if meta["product"] == "article":
        number, grant = grants._matching_attempt(ledger, request)
        if not grant or ledger.attempt_state(number) != "reserved":
            return False
    else:
        number, grant = ledger.search_for(ledger_id=request["roo_points_ledger_id"])
        if number in ledger.searches_released:
            return False
    return (grant and grant.user_id == meta["user_id"] and str(grant.pk) == request["roo_points_ledger_id"]
            and grant.reference_id == grants._reference(row.client_request_id))


def _recheck(session, user, row):
    from .editorial_catalog import discovery_audience_context
    from .founder_journey_cohort import organization_has_website
    from .research_workspace import require_research_admission
    org = session._context.organization
    request = row.payload["request"]
    meta = _owned(row, session._context, user)
    if (org.domain != request["domain"] or founder_actor_id_for_user(user) != row.payload["actor_id"]
            or request["slack_user_id"] != row.payload["actor_id"] or digest(request) != meta["request_hash"]
            or not _payment_active(row)):
        raise _denied()
    from .reviewed_inputs import _profile
    current = _profile(session)
    if current.get("blocked") or ("websiteRevision" in current and any(
            current[key] != meta["versions"][key] for key in ("siteRevision", "acceptedProfileRevision"))):
        raise _denied()
    if meta["product"] == "research":
        if (session._context.role != "owner" or not organization_has_website(org)
                or discovery_audience_context(session.strategy, request) != request.get("research_audience")):
            raise _denied()
        require_research_admission(session._config, org, row.client_request_id)
    else:
        _confirmed_article(session, meta, request)
        if meta["quote"]["price"] and str(_payer(session, user, meta["quote"]["price"]).pk) != row.payload["billing_user_id"]:
            raise _denied()


def recheck(row):
    """No later edit is projected into an accepted request. Recheck access before sending it."""
    from integrations.services.article_generation import ArticleGenerationError, require_article_activation
    meta = row.payload[ORDER]
    user = get_user_model().objects.filter(pk=meta["user_id"], is_active=True).first()
    company = VibeRaisingCompany.objects.filter(pk=meta["company_id"], organization_id=row.organization_id).first()
    if user is None or company is None:
        raise _denied()
    profile = VibeRaisingProfile.objects.filter(user=user).first()
    context = FounderCompanyContext(profile=profile, organization=row.organization, company=company)
    try:
        with locked_briefs(context, user, write=True) as session:
            _recheck(session, user, row)
        if meta["product"] == "article":
            require_article_activation(domain=row.organization.domain, user=user, actor_id=row.payload["actor_id"],
                                       article_request=row.payload["request"], started=True)
    except (ArticleGenerationError, BriefError, ValueError):
        raise _denied() from None


def matches(row, reply):
    """A contradictory acknowledgement cannot establish delivery or a refusal."""
    from .run_state import ARTICLE_WORKFLOWS
    if not isinstance(reply, dict):
        return False
    workflows = ARTICLE_WORKFLOWS if row.payload["endpoint"] == "article" else {row.payload["workflow"]}
    if reply.get("workflow") is not None and (not isinstance(reply["workflow"], str)
                                               or reply["workflow"] not in workflows):
        return False
    identifiers = [reply[key] for key in ("run_id", "runId") if reply.get(key) is not None]
    if identifiers and any(not isinstance(key, str) or not key or key != key.strip()
                           or key != identifiers[0] for key in identifiers):
        return False
    for key, expected in (("client_request_id", row.client_request_id), ("endpoint", row.payload["endpoint"]),
                          ("domain", row.organization.domain)):
        if reply.get(key) is not None and reply[key] != expected:
            return False
    request = row.payload["request"]
    echo = reply.get("run_request") or {}
    return isinstance(echo, dict) and all(echo[key] == request.get(key) for key in (
        "topic", "target_keyword", "source_run_id", "topic_candidate_id", "author_id", "default_author_name",
        "default_author_profile", "article_voice", "reviewed_instructions", "reviewed_research", "client_request_id",
        "context", "requested_topic_count", "custom_topic_keyword", "content_island_slug") if key in echo)


def callback_delivery(row, known, reply):
    """An authenticated callback can be durable before the remote key lookup catches up."""
    runs = list(ContentFactoryRun.objects.filter(
        organization_id=row.organization_id,
        run_request__client_request_id=row.client_request_id,
    ).exclude(run_id=row.client_request_id)[:2])
    if not runs:
        return None
    run = runs[0]
    saved, request = run.run_request, row.payload["request"]
    if (len(runs) != 1 or known in {"rejected", "received_not_started"}
            or any(reply.get(key) and reply[key] != run.run_id for key in ("run_id", "runId"))
            or any(saved.get(key) != request.get(key) for key in (
                "reviewed_research", "reviewed_instructions", "roo_points_ledger_id",
                "roo_points_requested_by_user_id", "roo_points_billing_user_id", "roo_points_cost"))):
        return "awaiting_resolution", "reviewed_identity_unconfirmed", ""
    return accept(row, {"run_id": run.run_id}, recovered=True)


def _bound(row, run_id):
    from .dispatch_binding import bind_dispatch_token_run
    from .run_state import ARTICLE_WORKFLOWS
    if not run_id or run_id == row.client_request_id or len(run_id) > 100:
        return None
    workflows = ARTICLE_WORKFLOWS if row.payload["endpoint"] == "article" else {row.payload["workflow"]}
    runs = ContentFactoryRun.objects.select_for_update()
    original = runs.filter(run_id=row.client_request_id).first()
    current = runs.filter(run_id=run_id).first()
    for run in (original, current):
        if run and (run.organization_id != row.organization_id or run.domain != row.organization.domain
                    or run.workflow not in workflows or run.run_request.get("client_request_id") != row.client_request_id):
            return None
    if original:
        current = bind_dispatch_token_run(client_request_id=row.client_request_id, remote_run_id=run_id)
    if current is None:
        return None
    request = dict(current.run_request)
    for flag in ("dispatch_pending_resolution", "portable_dispatch_intent_reserved"):
        request.pop(flag, None)
    current.run_request = request
    current.save(update_fields=["run_request", "updated_at"])
    return current


@transaction.atomic
def accept(row, body, *, recovered):
    """A response can confirm an identity. It cannot overwrite an earlier callback."""
    from .vibe_marketing_views import _create_local_run
    run_id = str(body.get("run_id") or body.get("runId") or "").strip()
    run = _bound(row, run_id) if matches(row, body) else None
    if run is None:
        return "awaiting_resolution", "reviewed_identity_unconfirmed", ""
    # Preserve a callback that reached this row before the POST response.
    _create_local_run(workflow=row.payload["workflow"], domain=row.organization.domain, actor_id=row.payload["actor_id"],
                      payload=row.payload["request"], remote_data={**body, "run_id": run_id,
                      "dispatch_recovered_by_key": recovered or bool(run.last_event_emitted_at)
                      or run.status not in {"queued", "pending"}})
    return "delivered", "", run_id


@transaction.atomic
def fail_unstarted(row, *, reason):
    """Only a verified refusal with an unchanged provisional run can release the charge."""
    from .dispatch_outbox import refund_dispatch
    run = ContentFactoryRun.objects.select_for_update().filter(
        run_id=row.client_request_id, organization=row.organization,
        run_request__client_request_id=row.client_request_id).first()
    if (not run or run.status not in ("queued", "pending", "failed")
            or (run.status != "failed" and not run.run_request.get("dispatch_pending_resolution"))
            or ContentFactoryRun.objects.filter(
                organization=row.organization, run_request__client_request_id=row.client_request_id,
            ).exclude(pk=run.pk).exists()):
        return "awaiting_resolution"
    request = dict(run.run_request)
    request.pop("dispatch_pending_resolution", None)
    request.pop("portable_dispatch_intent_reserved", None)
    run.status = "failed"
    run.current_step = "dispatch_failed"
    run.run_request = request
    run.save(update_fields=["status", "current_step", "run_request", "updated_at"])
    refund_dispatch(row, reason=reason)
    if row.payload[ORDER]["quote"]["price"] and not returned(original_spend(row)):
        return "refund_pending"
    return "failed"
