from __future__ import annotations

from .commands import ContentCommand

from workflow_runs.status import (
    normalize_run_status as _normalize_remote_run_status,
    normalize_step_status as _normalize_remote_step_status,
)

import copy
import hashlib
import logging
import math
import os
import re
import uuid
import time
from contextlib import nullcontext

from .website_contract import WebsiteAuthorityError
from .run_billing_privacy import public_run_payload
from .run_cancellation import (
    DRAFT_DELETE_KEEPS_STATUSES,
    DRAFT_DELETED_AT_KEY,
    cancellation_payload,
    cancellation_request_fields,
    hidden_by_draft_delete,
    normalize_cancellation,
    step_message,
)
from datetime import timedelta, timezone as datetime_timezone
from urllib.parse import urlencode
from xml.etree import ElementTree

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import DatabaseError, OperationalError, connection, transaction
from django.db.models import Count, Max, Prefetch, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.text import slugify
from django.utils.dateparse import parse_datetime
from django.utils import timezone
from rest_framework import status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from content_factory import startup_words
from content_factory.activation import article_capabilities
from content_factory.authors import (
    author_profile_for_renderer,
    normalize_authors,
    resolve_default_author,
)
from content_factory.contract import CONTENT_FACTORY_REQUEST_SOURCE
from content_factory.baseline_metrics import baseline_display_metrics
from content_factory.baseline_ai_evidence import ai_answer_metadata, compact_ai_providers
from content_factory.dispatch_binding import bind_dispatch_token_run, run_is_dispatch_token_keyed, reserve_portable_dispatch_intent, bind_portable_dispatch_snapshot
from content_factory.editorial_catalog import article_brief_for_catalog
from content_factory.article_voice import (
    ArticleVoiceError,
    article_voice_for_dispatch,
    article_voice_payload,
    save_article_voice,
    validate_article_voice,
)
from content_factory.google_baseline import collect_verified_google_metrics, google_baseline_connection_status
from content_factory.run_state import ARTICLE_WORKFLOWS, active_retry_signal, clear_obsolete_active_run_blockers
from content_analytics.services.config import public_analytics_config
from content_factory.article_placements import current_articles, shown_articles
from content_factory.article_publish_status import (
    article_bucket,
)
from content_factory.models import (
    ArticlePublishStatus,
    ContentFactoryHealingPromotionState,
    ContentFactoryHealingRecord,
    AISaturation,
    ClusterMembership,
    ContentIsland,
    ContentIslandEdge,
    ContentIslandKeyword,
    ContentIslandStatus,
    KeywordStatus,
    KeywordVelocity,
    OrganizationContentConfig,
    PAQuestion,
    ResearchedKeyword,
    SemanticCluster,
    TopicFeedback,
    WebsiteBaselineSnapshot,
    WrittenArticle,
)
from content_factory.serializers import ContentIslandGraphSerializer
from content_factory.startup_words import people
from content_factory.topic_metrics import difficulty_metrics, finite_number, metric_history_recency, topic_metric_payload, value_for
from content_factory.topic_feedback import (
    list_topic_feedback,
    normalize_topic_feedback_keyword,
    record_topic_feedback,
    restore_topic_feedback,
    serialize_topic_feedback,
)
from .founder_library_commands import atomic_author_settings
from content_factory.topic_coverage import (
    AT_WORK,
    SaidOnce,
    build_topic_coverage_memory,
    each_topic_once,
    match_covered_topic,
)
from content_factory.vibe_marketing_workflows import (
    DISCOVERY_WORKFLOWS,
    VIBE_MARKETING_WORKFLOWS,
    is_living,
)
from founder_tools.profile_fields import company_avatar_url
from founder_tools import membership
from founder_tools.models import VibeRaisingCompany
from founder_tools.services import (
    CompanyDomainChangeBlocked,
    CompanyDomainClaimedError,
    DuplicateCompanyDomainError,
    apply_company_domain_change,
    apply_shared_startup_details,
    actor_ids_for_user,
    assert_company_domain_available,
    claimed_organization,
    domain_is_available_to,
    ensure_company_organization,
    founder_actor_id_for_user,
    get_founder_company_context,
    get_or_create_founder_profile,
    normalize_company_domain,
    normalize_company_linkedin_url,
    queue_domain_claim_alert,
    resolve_active_company,
    string_list_from_value,
)
from vibe_raising.validators import (
    format_acn,
    is_registered_company_entity_type,
    normalize_abn,
    normalize_acn,
    validate_acn_checksum,
)
from vibe_raising.registration import company_registration_status, set_unverified_company_abn
from integrations import http_client
from integrations.http_client import require_unlocked_remote_call
from integrations.services.article_generation import ArticleGenerationError
from organizations.models import Organization
from workflow_runs.models import (
    ContentFactoryApprovalState,
    ContentFactoryRun,
    ContentFactoryRunStep,
    ContentFactoryRunStatus,
    ContentFactoryStepStatus,
)
from workflow_runs.sanitization import sanitize_json_for_postgres
from content_factory.billing import (
    CONTENT_FACTORY_ACTION_ARTICLE_GENERATION,
    CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION,
    build_roo_points_authorization_payload,
    build_roo_points_payload,
    get_content_factory_ai_agent_required_points,
    get_content_factory_article_cost_points,
    get_content_factory_research_cost_points,
    is_free_content_factory_domain,
)
from integrations.services.article_generation import (
    InsufficientRooPointsError,
    charge_content_factory_request_for_user,
    charge_content_factory_topic_generation_for_user,
    refund_content_factory_request_for_user,
    refund_content_factory_topic_generation_for_user,
)


logger = logging.getLogger(__name__)


BASELINE_WORKFLOWS = {"website_baseline"}
DISCOVERY_TOPIC_CANDIDATE_STATUSES = {
    ContentFactoryRunStatus.AWAITING_CONFIRMATION,
    ContentFactoryRunStatus.COMPLETED,
}
RECENT_DISCOVERY_TOPIC_RUN_LIMIT = 12
RESEARCH_WRITES_TITLES_WITHIN = timedelta(hours=1)  # One that takes longer has stopped without telling us.
CONTENT_ISLAND_METADATA_KEYS = (
    "pillarSlug",
    "pillarName",
    "pillarKeyword",
    "pillarIconKey",
    "pillarColorKey",
)
BASELINE_FRESH_DAYS = 30
RUNNING_RUN_STATUSES = {ContentFactoryRunStatus.QUEUED, ContentFactoryRunStatus.RUNNING}
FAILED_RUN_STATUSES = {ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.BLOCKED, ContentFactoryRunStatus.CANCELLED, ContentFactoryRunStatus.DENIED}
STARTUP_AUTOFILL_ACTIVE_REUSE_WINDOW = timedelta(minutes=30)


def _camel_list(value):
    return string_list_from_value(value)


def _request_value(data, *keys, default=None):
    for key in keys:
        if key in data:
            return data.get(key)
    return default


def _bool_from_request(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _company_id_from_request(request):
    return (
        request.query_params.get("company_id")
        or request.query_params.get("companyId")
        or request.data.get("company_id")
        or request.data.get("companyId")
    )


def _request_flag(request, *keys) -> bool:
    for key in keys:
        value = request.data.get(key)
        if value is None:
            continue
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}
    return False


def _resolve_profile_company_or_response(request):
    """Resolve (profile, company) honouring an explicit per-request company_id.

    Mirrors ``_resolve_context_or_response`` for views that operate on the
    company row itself (settings/avatar) rather than a full org context, so a
    multi-startup founder's request lands on the company the UI shows instead
    of whatever ``active_company`` happens to be.
    """
    profile = get_or_create_founder_profile(request.user)
    company_id = _company_id_from_request(request)
    if company_id:
        try:
            company = membership.companies_for_user(request.user).get(pk=company_id)
        except (VibeRaisingCompany.DoesNotExist, ValueError, DjangoValidationError):
            return profile, None, Response({"detail": "Company not found."}, status=status.HTTP_404_NOT_FOUND)
    else:
        company = resolve_active_company(profile)
    if company is None:
        return profile, None, Response(
            {"detail": "Create or select a founder company first.", "redirect": "/founder-tools/company-setup"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return profile, company, None


def _resolve_context_or_response(request, *, require_domain=True):
    try:
        context = get_founder_company_context(request.user, company_id=_company_id_from_request(request))
    except VibeRaisingCompany.DoesNotExist:
        return None, Response(
            {"detail": "Create or select a founder company first.", "redirect": "/founder-tools/company-setup"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except PermissionError:
        return None, Response({"detail": "Only founders can access Vibe Marketing."}, status=status.HTTP_403_FORBIDDEN)
    except Exception as exc:
        if require_domain:
            return None, Response({"detail": str(exc) or "Company domain is required."}, status=status.HTTP_400_BAD_REQUEST)
        return None, Response({"detail": str(exc) or "Unable to resolve company."}, status=status.HTTP_400_BAD_REQUEST)

    if require_domain and not normalize_company_domain(context.company.domain):
        return None, Response({"detail": "Company domain is required."}, status=status.HTTP_400_BAD_REQUEST)
    return context, None


def _get_config(organization):
    config, _created = OrganizationContentConfig.objects.get_or_create(organization=organization)
    return config


def _refresh_article_editorial_payload(*, organization, payload, superseded=None):
    """Revalidate at an effect boundary; an outage is not an empty catalogue.

    This is a fresh read, not a lease across a later billing or HTTP operation.
    The receiving worker must still validate current policy at its boundaries.
    ``superseded`` (plan B9) names how a brief whose customer profile was only
    re-saved as a newer approved version is treated; see
    ``editorial_catalog.superseded_brief``.
    """
    try:
        config = OrganizationContentConfig.objects.filter(organization=organization).only("pillar_strategy").first()
        if config is None:
            return Response(
                {"detail": "Article policy is unavailable. Reload before trying again.", "field": "editorialBrief", "code": "editorial_catalog_unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        try:
            brief = article_brief_for_catalog(config.pillar_strategy, payload)
        except ValueError:
            if not superseded:
                raise
            from content_factory.editorial_catalog import superseded_brief
            brief = superseded_brief(config.pillar_strategy, payload, superseded)
            if brief is None:
                raise
    except DatabaseError:
        code = "editorial_catalog_unavailable"
        return Response(
            {"detail": "Article policy could not be checked. Reload before trying again.", "field": "editorialBrief", "code": code},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    except ValueError as exc:
        return Response(
            {"detail": f"{exc}. Review the current audience and offer before trying again.", "field": "editorialBrief", "code": "editorial_brief_invalid"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if brief is not None:
        payload.pop("editorialBrief", None)
        payload["editorial_brief"] = brief
    return None


def _roo_points_balance_for_user(user) -> int:
    from roo.services import PointsService

    # Quoting an article or displaying a journey must not open a wallet.
    balance_data = PointsService.get_balance(user, create=False)
    try:
        return int(balance_data.get("available_microroo") or 0) // 1_000_000
    except (TypeError, ValueError):
        return 0


def _roo_points_response(*, domain: str, action: str, current_balance: int, cost_points: int = 0) -> Response:
    return Response(
        build_roo_points_payload(
            domain=domain,
            action=action,
            current_balance=current_balance,
            required_points=get_content_factory_ai_agent_required_points(domain),
            cost_points=cost_points,
        ),
        status=status.HTTP_402_PAYMENT_REQUIRED,
    )


def _require_roo_points_for_ai_agent(user, *, domain: str, action: str):
    from content_factory.billing import check_free_setup_daily_cap, free_setup_actions
    free_research = action in free_setup_actions()
    # Only the named free actions skip the floor. Every other AI action
    # still needs 6 points even though its quoted cost is 0.
    required_points = get_content_factory_ai_agent_required_points(domain)
    if required_points <= 0:
        return None, None
    current_balance = _roo_points_balance_for_user(user)
    if free_research and current_balance < required_points:
        # The free waiver for founders below the floor, capped per account.
        # A founder with points keeps today's uncapped path.
        check_free_setup_daily_cap(user, action)
        return None, None
    if current_balance < required_points:
        return _roo_points_response(
            domain=domain,
            action=action,
            current_balance=current_balance,
            cost_points=0,
        ), current_balance
    return None, current_balance


def _record_free_setup_research(user, *, action: str, gate_balance, run) -> None:
    """Count a started free setup research run against the account's daily cap.

    The gate returns no balance only when the free waiver let the request
    through; a run that failed to queue costs the founder no use.
    """
    from content_factory.billing import free_setup_actions, record_free_setup_use
    if (gate_balance is not None or action not in free_setup_actions()
            or run is None or getattr(run, "status", None) in FAILED_RUN_STATUSES):
        return
    record_free_setup_use(user, action)


def _mark_roo_points_gate_authorized(payload: dict, *, domain: str, action: str, current_balance: int | None) -> None:
    from content_factory.billing import free_setup_actions
    free = action in free_setup_actions() or is_free_content_factory_domain(domain)
    payload.update(
        build_roo_points_authorization_payload(
            domain=domain,
            action=action,
            cost_points=0,
            required_points=0 if free else get_content_factory_ai_agent_required_points(domain),
            current_balance=current_balance,
            billing_status="free" if free else "gated",
        )
    )


def _quoted_price_response(request, *, cost_points, require_quote=False, ask_again=False):
    """The refusal that names the price of today, or None when it was agreed to. ``ask_again`` refuses in any case."""
    expected = _request_value(request.data, "expectedCostPoints", "expected_cost_points", default=None)
    if expected is None and not require_quote and not ask_again:
        return None  # Research and verified original-paid retries retain compatibility.
    # A confirmed quote is a spending ceiling. A cheaper current price needs
    # no second confirmation; a higher one must be reviewed before admission.
    if ask_again or isinstance(expected, bool) or not isinstance(expected, int) or expected < cost_points:
        return Response({"detail": "The Roo point price changed. Review the updated price before continuing.",
                         "code": "roo_points_quote_changed", "costPoints": cost_points}, status=409)
    return None


def _validate_article_start_admission(context, user, actor_id, article_request):
    """Perform provider-backed admission outside the charge transaction."""
    from integrations.services.article_generation import require_article_activation
    require_article_activation(domain=context.organization.domain, actor_id=actor_id, user=user, article_request=article_request)


class _FreeArticleUnavailable(Exception):
    """Roll back an article start whose free attempt could not be reserved."""


def _charge_roo_points_for_article(request, *, context, payload: dict):
    from content_factory.service_capabilities import require_writable
    require_writable()
    from . import first_article_entitlement as first_article
    article_price = get_content_factory_article_cost_points(context.organization.domain, user=request.user)
    free_quote = False
    if first_article.free_first_article_enabled():
        # One free first article per startup. A replay of a live attempt keeps
        # its 0 quote; an old client asking for review_draft keeps the price.
        free_config = _get_config(context.organization)
        free_quote = first_article.quote_is_free(organization=context.organization, user=request.user,
            client_request_id=str(payload.get("client_request_id")
                or _request_value(request.data, "client_request_id", "clientRequestId", default="") or "").strip(),
            data=payload, config=free_config)
        if not free_quote and first_article.entitlement_state(context.organization, request.user,
                config=free_config)["limit"] == "attempts":
            first_article.note_attempts_exhausted(context.organization)
    quote_error = _quoted_price_response(request, cost_points=0 if free_quote else article_price, require_quote=True)
    if quote_error is not None and free_quote:
        return None, None, None, quote_error
    if quote_error is not None:
        # A retry keeps the recorded debit even after a benefit expires. This
        # read only selects the quote; consent, payload and ledger ownership
        # are still revalidated by the ordinary transaction below.
        existing_key = str(payload.get("client_request_id")
            or _request_value(request.data, "client_request_id", "clientRequestId", default="") or "").strip()
        if existing_key:
            from .company_billing import resolve_content_billing_user
            from integrations.services.article_generation import _original_article_admission_points
            try:
                payer = resolve_content_billing_user(request.user, context.organization.domain)
                original_cost = _original_article_admission_points(payer, existing_key,
                    domain=context.organization.domain, organization_id=context.organization.pk)
            except (ArticleGenerationError, WebsiteAuthorityError):
                original_cost = 0
            if original_cost:
                quote_error = _quoted_price_response(request, cost_points=original_cost)
        if quote_error is not None:
            return None, None, None, quote_error
    editorial_error = _refresh_article_editorial_payload(organization=context.organization, payload=payload)
    if editorial_error is not None:
        return None, None, None, editorial_error
    domain = context.organization.domain
    client_request_id = str(
        payload.get("client_request_id")
        or _request_value(request.data, "client_request_id", "clientRequestId", default="")
        or f"vibe-article:{context.organization.id}:{uuid.uuid4().hex}"
    ).strip()
    payload["client_request_id"] = client_request_id
    from .article_request_identity import stabilize_article_request_metadata
    try:
        stabilize_article_request_metadata(payload, organization=context.organization, user=request.user)
    except WebsiteAuthorityError as exc:
        return None, None, None, Response(exc.as_dict(), status=exc.status)
    # The dispatch row hashes the complete request: stamp the run before that,
    # so a later dispatch finds the same stamp.
    from .p2_foundation import stamp_run_request
    stamp_run_request(payload, organization=context.organization)
    actor_id = founder_actor_id_for_user(request.user)
    article_request = {
        **payload,
        "expected_cost_points": request.data.get("expected_cost_points", request.data.get("expectedCostPoints")),
        "user_email": getattr(request.user, "email", ""),
        "user_first_name": getattr(request.user, "first_name", ""),
        "user_last_name": getattr(request.user, "last_name", ""),
        "user_avatar_url": getattr(request.user, "avatar_url", ""),
    }
    try:
        _validate_article_start_admission(context, request.user, actor_id, article_request)
    except (ArticleGenerationError, WebsiteAuthorityError) as exc:
        return None, None, None, Response({"detail": str(exc), "code": getattr(exc, "code", "article_admission_required")}, status=409)
    try:
        with transaction.atomic():
            # Admission may call providers; it stays outside this transaction.
            from .first_article_commands import recheck_current_claim
            recheck_current_claim(context, request.user, payload)
            from .paid_article_commands import recheck_current_claim as recheck_paid_http_claim
            recheck_paid_http_claim(context, request.user, payload)
            entitlement = None
            if free_quote:
                # Same organisation lock and transaction as the dispatch row. The price is ours: an app may have shown
                # the full one and had it confirmed, as the phone app does for an idea.
                entitlement = first_article.reserve_entitlement(organization=context.organization, user=request.user,
                    client_request_id=client_request_id, data={**article_request, "expected_cost_points": 0},
                    config=_get_config(context.organization))
                if entitlement is None:
                    raise _FreeArticleUnavailable()
            if entitlement is not None:
                charged_user, charge_ledger, charge_amount = request.user, None, 0
            else:
                charged_user, charge_ledger, charge_amount = charge_content_factory_request_for_user(
                    user=request.user,
                    actor_id=actor_id,
                    article_request=article_request,
                    resolved_domain=domain,
                    prevalidated_admission=True,
                )
            payload.update(
                first_article.entitled_authorization(domain=domain, action=CONTENT_FACTORY_ACTION_ARTICLE_GENERATION,
                    ledger=entitlement)
                if entitlement is not None else
                build_roo_points_authorization_payload(
                    domain=domain,
                    action=CONTENT_FACTORY_ACTION_ARTICLE_GENERATION,
                    cost_points=charge_amount,
                    required_points=charge_amount,
                    current_balance=_roo_points_balance_for_user(charged_user) if charged_user.pk == request.user.pk else None,
                    billing_status="charged" if charge_amount > 0 else "free",
                    ledger_id=getattr(charge_ledger, "id", None),
                )
            )
            payload.update(roo_points_requested_by_user_id=request.user.pk, roo_points_billing_user_id=charged_user.pk)
            if entitlement is not None:
                # A start-failure refund reads this request: the stamp routes it
                # to the attempt release instead of a points credit.
                article_request.update({key: value for key, value in payload.items() if key.startswith("roo_points_")})
            from content_factory.dispatch_outbox import reserve_dispatch
            payload["dispatch_outbox_reserved"] = True
            reserve_dispatch(organization=context.organization, payload=payload,
                billing_user_id=charged_user.pk, actor_id=actor_id)
    except _FreeArticleUnavailable:
        # The free attempt went elsewhere between quote and lock (a cap or a
        # second press). Nothing was written: quote the price, also to who agreed
        # to it. An answer without a refusal would start an article that nobody
        # paid for and that is not the free one either.
        return None, None, None, _quoted_price_response(request, cost_points=article_price, ask_again=True)
    except InsufficientRooPointsError as exc:
        # Older apps treat any 402 as a reason to top up the current account.
        # Check the server's original payer stamp, even on a legacy exception.
        if (article_request.get("roo_points_billing_user_id", request.user.pk) != request.user.pk
                or exc.payload.get("code") == "company_billing_insufficient_points"):
            from .billing import company_points_refusal
            return None, None, None, Response(company_points_refusal(), status=status.HTTP_409_CONFLICT)
        return None, None, None, Response(
            getattr(exc, "payload", None) or build_roo_points_payload(
                domain=domain,
                action="article_generation",
                current_balance=_roo_points_balance_for_user(request.user),
                required_points=get_content_factory_article_cost_points(domain, user=request.user),
                cost_points=get_content_factory_article_cost_points(domain, user=request.user),
            ),
            status=status.HTTP_402_PAYMENT_REQUIRED,
        )

    except (ArticleGenerationError, WebsiteAuthorityError) as exc:
        return None, None, None, Response({"detail": str(exc), "code": getattr(exc, "code", "company_billing_founder_unavailable")}, status=409)

    return charged_user, charge_ledger, article_request, None


def _charge_roo_points_for_content_island_topic_generation(request, *, context, payload: dict, scope_request_id=True,
        first_topic_batch=False, request_prefix="vibe-research:"):
    """Charge (or grant) a topic research batch and stamp its billing authorization.

    ``first_topic_batch`` marks the article research start, whose first batch
    of up to four topics is free for a startup that still has its free first
    article. Island research always keeps its price. ``request_prefix`` says who
    asked: the request id is the one thing of an order that every worker report
    brings back.
    """
    from content_factory.service_capabilities import require_writable
    require_writable()
    content_island_slug = str(payload.get("content_island_slug") or "").strip()
    # Bound the slug embedded in the generated id: it lands in Ledger.reference_id AND
    # ContentFactoryJob.client_request_id, both CharField(max_length=100). A long island
    # slug (e.g. "australian-standards-aligned-arboricultural-documentation") pushed the
    # id past 100 and 500'd the charge with StringDataRightTruncation (arb-gen.com,
    # 2026-07-09). The trailing uuid keeps it unique; the slug is only a trace.
    _island_trace = (content_island_slug or "unknown")[:24]
    client_request_id = str(
        payload.get("client_request_id")
        or _request_value(request.data, "client_request_id", "clientRequestId", default="")
        or f"vibe-content-island-topics:{context.organization.id}:{_island_trace}:{uuid.uuid4().hex}"
    ).strip()
    # Scope caller retries to their account and company; remote dispatch and ledger
    # use the same durable id, including after a transport timeout.
    if scope_request_id:
        client_request_id = request_prefix + hashlib.sha256(
            f"{request.user.pk}:{context.company.pk}:{client_request_id}".encode()).hexdigest()
    def charge(http_proof):
        return _admit_topic_charge(request, context=context, payload=payload, first_topic_batch=first_topic_batch,
                                   client_request_id=client_request_id, http_proof=http_proof, request_prefix=request_prefix)

    if not payload.get("mcp_request_hash") and (first_topic_batch or payload.get("island_research_brief")):
        from .research_http_commands import admit_http
        return admit_http(request, context, payload, client_request_id, charge=charge)
    return charge(None)


def _admit_topic_charge(request, *, context, payload, first_topic_batch, client_request_id, http_proof, request_prefix):
    from . import first_article_entitlement as first_article
    domain = context.organization.domain
    cost_points = get_content_factory_research_cost_points(domain, payload.get("requested_topic_count", 4))
    content_island_slug = str(payload.get("content_island_slug") or "").strip()
    try:
        within_free_batch = int(payload.get("requested_topic_count", 4)) <= first_article.FREE_TOPIC_BATCH_MAX
    except (TypeError, ValueError):
        within_free_batch = False
    # A replay of the granted batch keeps its 0 quote.
    free_batch = (bool(first_topic_batch) and within_free_batch
        and first_article.topic_batch_quote_free(context.organization, request.user, client_request_id))
    if request_prefix == "approved-ideas:" and not free_batch:
        return None, None, Response({"code": "offer_unavailable"}, status=409)
    if free_batch and payload.get("accepted_profile"):
        from .website_research import current, has_idea_inputs
        review = current(context.organization)
        profile = payload["accepted_profile"]
        scoped = content_island_slug or payload.get("custom_topic_keyword")
        if (review.get("acceptedProfileRevision") != payload["accepted_profile_revision"]
                or review.get("review") != "saved"
                or (not scoped and not has_idea_inputs(profile.get("seed_keywords", []),
                        profile.get("competitors", []), profile.get("excluded_competitors", [])))):
            return None, None, Response({"code": "review_required"}, status=409)
    quote_error = _quoted_price_response(request, cost_points=0 if free_batch else cost_points)
    if quote_error is not None:
        return None, None, quote_error
    payload["client_request_id"] = client_request_id
    actor_id = founder_actor_id_for_user(request.user)
    article_request = {
        **payload,
        "user_email": getattr(request.user, "email", ""),
        "user_first_name": getattr(request.user, "first_name", ""),
        "user_last_name": getattr(request.user, "last_name", ""),
        "user_avatar_url": getattr(request.user, "avatar_url", ""),
    }
    # Legacy searches keep their existing settlement policy. Reserve a durable
    # retry in the same transaction as the grant or charge before dispatch.
    durable = bool(payload.get("mcp_request_hash")) or http_proof is not None
    # The free grant rolls back with its outbox row, like a spend.
    with transaction.atomic() if durable or free_batch else nullcontext():
        grant = None
        if free_batch:
            if payload.get("accepted_profile"):
                from .website_research import _lock
                _, _, locked = _lock(context.company)
                if (locked["acceptedProfileRevision"] != payload["accepted_profile_revision"]
                        or locked["publicUrl"] != payload["accepted_profile"]["public_url"]
                        or locked["review"] != "saved"):
                    return None, None, Response({"code": "stale_save"}, status=409)
            grant = first_article.grant_topic_batch(organization=context.organization, user=request.user,
                client_request_id=client_request_id, requested_topic_count=payload.get("requested_topic_count", 4))
            if grant is None:
                # The free batch went elsewhere between quote and lock: quote the price.
                return None, None, _quoted_price_response(request, cost_points=cost_points, ask_again=True)
        try:
            if grant is not None:
                charged_user, charge_ledger, charge_amount = request.user, None, 0
            else:
                charged_user, charge_ledger, charge_amount = charge_content_factory_topic_generation_for_user(
                    user=request.user,
                    actor_id=actor_id,
                    article_request=article_request,
                    resolved_domain=domain,
                )
        except InsufficientRooPointsError as exc:
            return None, None, Response(
                getattr(exc, "payload", None) or build_roo_points_payload(
                    domain=domain,
                    action=CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION,
                    current_balance=_roo_points_balance_for_user(request.user),
                    required_points=cost_points,
                    cost_points=cost_points,
                ),
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )
        except ArticleGenerationError as exc:
            return None, None, Response(
                {"detail": str(exc), "code": "roo_points_billing_required"},
                status=status.HTTP_409_CONFLICT,
            )

        if grant is not None:
            stamp = first_article.entitled_authorization(domain=domain, ledger=grant,
                action=CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION if content_island_slug else "topic_discovery")
            payload.update(stamp)
            # A start-failure refund reads this request: the stamp releases the grant.
            article_request.update(stamp)
        else:
            payload.update(
                build_roo_points_authorization_payload(
                    domain=domain,
                    action=CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION,
                    cost_points=charge_amount,
                    required_points=cost_points,
                    current_balance=_roo_points_balance_for_user(request.user),
                    billing_status="charged" if charge_amount > 0 else "free",
                    ledger_id=getattr(charge_ledger, "id", None),
                )
            )
        if durable:
            from .dispatch_outbox import reserve_dispatch
            payload.update(dispatch_outbox_reserved=True,
                roo_points_requested_by_user_id=request.user.pk,
                roo_points_billing_user_id=charged_user.pk)
            if not payload.get("mcp_request_hash"):
                payload["mcp_company_id"] = str(context.company.pk)
            exploration = bool(payload.get("island_research_brief"))
            row = reserve_dispatch(organization=context.organization, payload=payload,
                endpoint="island-research" if exploration else "discovery",
                workflow="island_refresh" if exploration else "auto_discovery",
                billing_user_id=charged_user.pk, actor_id=actor_id)
            if http_proof is not None:
                from .research_http_commands import bind_receipt
                bind_receipt(row, http_proof)
    return charged_user, article_request, None


def _refund_roo_points_for_article_start(*, charged_user, actor_id: str, article_request: dict, domain: str, reason: str):
    if not charged_user or not article_request:
        return None
    return refund_content_factory_request_for_user(
        user=charged_user,
        actor_id=actor_id,
        article_request=article_request,
        resolved_domain=domain,
        reason=reason,
    )


def _refund_roo_points_for_content_island_topic_start(*, charged_user, actor_id: str, article_request: dict, domain: str, reason: str):
    if not charged_user or not article_request:
        return None
    return refund_content_factory_topic_generation_for_user(
        user=charged_user,
        actor_id=actor_id,
        article_request=article_request,
        resolved_domain=domain,
        reason=reason,
    )


def _assign_config_actor(config, user) -> list[str]:
    actor_id = founder_actor_id_for_user(user)
    actor_aliases = actor_ids_for_user(user)
    current_actor_id = str(config.connected_slack_user_id or "").strip()
    update_fields = []
    if (
        not current_actor_id
        or current_actor_id in actor_aliases
        or current_actor_id.startswith("mlai_user:")
    ) and current_actor_id != actor_id:
        config.connected_slack_user_id = actor_id
        update_fields.append("connected_slack_user_id")
    return update_fields


def startup_of_request(request, *, without_website=False):
    """``(context, error)`` of the startup that a request is about. Somebody with several startups has to name it.

    The startup they opened last can change between two requests. ``without_website``: what they ask for is also
    there for a startup that has no website yet.
    """
    if without_website:
        from .no_website_capabilities import resolve_portable_context_or_response
        context, error = resolve_portable_context_or_response(request)
    else:
        context, error = _resolve_context_or_response(request)
    if error is None and not _company_id_from_request(request) and membership.companies_for_user(request.user).count() > 1:
        error = Response({"status": "company_context_required", "error": "company_context_required",
                          "detail": "Choose your startup again, then try once more."}, status=status.HTTP_409_CONFLICT)
    return context, error


def _run_belongs_to_context(run, context) -> bool:
    # Prefer the exact organization FK (populated from the unique domain on save).
    # Fall back to the normalized-domain compare for runs created before an
    # Organization existed (callback ingest), preserving prior behavior.
    if run.organization_id is not None:
        return run.organization_id == context.organization.id
    return normalize_company_domain(run.domain) == normalize_company_domain(context.organization.domain)


def _latest_runs_for_org(organization, limit=24, *, config=None):
    from .research_workspace import current_research_runs
    from .vibe_marketing_workflows import living_runs
    from django.db.models import Q
    # Intake runs are private review proposals. A reassigned domain must not
    # reveal any previous tenant's runs or resurrect retired suggestions.
    rows = ContentFactoryRun.objects.filter(
        living_runs(), Q(organization=organization) | Q(organization__isnull=True),
        domain=organization.domain, workflow__in=VIBE_MARKETING_WORKFLOWS,
    ).exclude(status=ContentFactoryRunStatus.CANCELLED).exclude(run_request__has_key="intake_lookup_id")
    if config is None:
        config = _get_config(organization)
    rows = current_research_runs(rows, config).order_by("-updated_at")
    # A finished attempt kept by a draft delete is hidden like a cancelled run.
    selected_runs = [run for run in rows[:max(limit * 4, 48)] if not hidden_by_draft_delete(run.status, run.result)][:limit]
    # Prefetch only the final display window. Discarded candidates must not
    # acquire reverse-relation cycles that retain their large result JSON.
    from django.db.models import prefetch_related_objects
    prefetch_related_objects(selected_runs, "steps")
    return selected_runs


def _recent_discovery_topic_runs_for_org(organization, limit=RECENT_DISCOVERY_TOPIC_RUN_LIMIT, *, config=None):
    from .research_workspace import current_research_runs, research_config
    rows = ContentFactoryRun.objects.filter(
        domain=organization.domain,
        workflow__in=DISCOVERY_WORKFLOWS,
        status__in=DISCOVERY_TOPIC_CANDIDATE_STATUSES,
    )
    config = config if config is not None else research_config(organization)
    from .website_research import for_current_profile
    rows = for_current_profile(rows, organization, config)
    return list(current_research_runs(rows, config).order_by("-updated_at")[:limit])


def _active_startup_autofill_run_for_domain(domain, *, company):
    cutoff = timezone.now() - STARTUP_AUTOFILL_ACTIVE_REUSE_WINDOW
    return (
        ContentFactoryRun.objects.filter(
            domain=domain, organization_id=company.organization_id, run_request__company_id=str(company.pk),
            workflow="startup_autofill",
            status__in=RUNNING_RUN_STATUSES,
            updated_at__gte=cutoff,
        )
        .exclude(run_request__has_key="intake_lookup_id")
        .order_by("-updated_at")
        .first()
    )


def _first_non_empty_mapping_value(mapping, *keys):
    for key in keys:
        value = mapping.get(key)
        if value:
            return value
    return None


def _append_candidate_source(target, value):
    if isinstance(value, list):
        target.extend(value)
    elif isinstance(value, dict):
        target.append(value)
    elif isinstance(value, str):
        target.append(value)


def _content_island_metadata_from_mapping(mapping):
    if not isinstance(mapping, dict):
        return {}
    nested = mapping.get("content_island") or mapping.get("contentIsland") or {}
    nested = nested if isinstance(nested, dict) else {}
    return {
        "pillarSlug": mapping.get("pillarSlug")
        or mapping.get("pillar_slug")
        or mapping.get("contentIslandSlug")
        or mapping.get("content_island_slug")
        or nested.get("slug"),
        "pillarName": mapping.get("pillarName")
        or mapping.get("pillar_name")
        or mapping.get("contentIslandName")
        or mapping.get("content_island_name")
        or nested.get("name"),
        "pillarKeyword": mapping.get("pillarKeyword")
        or mapping.get("pillar_keyword")
        or mapping.get("contentIslandKeyword")
        or mapping.get("content_island_keyword")
        or nested.get("keyword"),
        "pillarIconKey": mapping.get("pillarIconKey")
        or mapping.get("pillar_icon_key")
        or mapping.get("contentIslandIconKey")
        or mapping.get("content_island_icon_key")
        or nested.get("iconKey")
        or nested.get("icon_key"),
        "pillarColorKey": mapping.get("pillarColorKey")
        or mapping.get("pillar_color_key")
        or mapping.get("contentIslandColorKey")
        or mapping.get("content_island_color_key")
        or nested.get("colorKey")
        or nested.get("color_key"),
    }


def _run_content_island_payload(run):
    """The island a run was dispatched for, or None for a non-island run.

    The frontend restores island identity from this after navigation; without it a
    recovered island-scoped run always reads back as "custom / your topic".
    """
    metadata = _content_island_metadata_from_mapping(getattr(run, "run_request", None) or {})
    if not any(metadata.values()):
        return None
    icon_key = metadata.get("pillarIconKey") or ""
    color_key = metadata.get("pillarColorKey") or ""
    return {
        "slug": metadata.get("pillarSlug") or "",
        "name": metadata.get("pillarName") or "",
        "keyword": metadata.get("pillarKeyword") or "",
        "iconKey": icon_key,
        "icon_key": icon_key,
        "colorKey": color_key,
        "color_key": color_key,
    }


def _extract_topic_candidates_from_result(result):
    if not isinstance(result, dict):
        return []
    raw_candidates = []
    inherited_island_metadata = _content_island_metadata_from_mapping(result)
    for mapping in (result, result.get("selection_data"), result.get("selection")):
        if not isinstance(mapping, dict):
            continue
        inherited_island_metadata = {
            **inherited_island_metadata,
            **{
                key: value
                for key, value in _content_island_metadata_from_mapping(mapping).items()
                if value
            },
        }
        _append_candidate_source(
            raw_candidates,
            _first_non_empty_mapping_value(
                mapping,
                "options",
                "topic_options",
                "topics",
                "topic_candidates",
                "candidates",
                "keywords",
                "keyword_options",
            ),
        )
        _append_candidate_source(raw_candidates, mapping.get("selected"))
    if not raw_candidates:
        return []

    candidates = []
    for index, raw in enumerate(raw_candidates):
        if isinstance(raw, str):
            candidates.append(
                {
                    "id": str(index),
                    "keyword": raw,
                    "title": raw,
                    "reason": "",
                    "source": "discovery",
                    **{key: value for key, value in inherited_island_metadata.items() if value},
                }
            )
            continue
        if not isinstance(raw, dict):
            continue
        keyword = str(
            raw.get("keyword")
            or raw.get("target_keyword")
            or raw.get("targetKeyword")
            or raw.get("query")
            or raw.get("topic")
            or raw.get("title")
            or ""
        ).strip()
        title = str(
            raw.get("title")
            or raw.get("display_title")
            or raw.get("displayTitle")
            or raw.get("suggested_title")
            or raw.get("suggestedTitle")
            or raw.get("custom_title")
            or raw.get("customTitle")
            or raw.get("angle")
            or raw.get("headline")
            or keyword
        ).strip()
        if not keyword and not title:
            continue
        reason = raw.get("reason") or raw.get("selection_reason") or raw.get("rationale") or raw.get("explanation") or ""
        opportunity_score = (
            raw.get("opportunity_score")
            if raw.get("opportunity_score") is not None
            else raw.get("opportunityScore")
            if raw.get("opportunityScore") is not None
            else raw.get("opportunityIndex")
        )
        raw_island_metadata = _content_island_metadata_from_mapping(raw)
        island_metadata = {
            key: raw_island_metadata.get(key) or inherited_island_metadata.get(key)
            for key in inherited_island_metadata.keys() | raw_island_metadata.keys()
        }
        candidates.append(
            {
                "id": str(raw.get("id") or raw.get("keyword_id") or index),
                "keyword": keyword or title,
                "title": title or keyword,
                "reason": str(reason),
                "source": str(raw.get("source") or "discovery"),
                "intent": raw.get("intent"),
                "opportunityScore": opportunity_score,
                "volume": raw.get("volume"),
                "volumeDisplay": raw.get("volume_display") or raw.get("volumeDisplay"),
                "trend": raw.get("trending_status") or raw.get("trend") or raw.get("trend_status"),
                "trendLabel": raw.get("trending_label") or raw.get("trendLabel"),
                "trendSourceLabel": raw.get("trend_source_label") or raw.get("trendSourceLabel"),
                "statsMeaning": raw.get("stats_meaning") or raw.get("statsMeaning"),
                "whyRecommended": raw.get("why_recommended") or raw.get("whyRecommended"),
                "recommendationReason": raw.get("recommendation_reason") or raw.get("recommendationReason"),
                "aiSearches": value_for(raw, "ai_search_volume", "aiSearches", "ai_searches"),
                "aiVolumeDisplay": raw.get("ai_volume_display") or raw.get("aiVolumeDisplay"),
                "relatedKeywords": raw.get("related_keywords") or raw.get("relatedKeywords") or [],
                "paaQuestions": raw.get("paa_questions") or raw.get("paaQuestions") or [],
                "sourceRunId": raw.get("source_run_id") or raw.get("sourceRunId"),
                **topic_metric_payload(raw),
                **{key: value for key, value in island_metadata.items() if value},
            }
        )
    return candidates


def _safe_number(value, default=0):
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _json_list(value):
    return value if isinstance(value, list) else []


def _latest_keyword_velocity(keyword):
    try:
        snapshot = keyword.velocity_snapshots.first()
    except Exception:
        snapshot = None
    if not snapshot:
        return None
    return {
        "velocityScore": snapshot.velocity_score,
        "trendStatus": snapshot.trend_status,
        "absoluteVolume": snapshot.absolute_volume,
        "dailyVolumes": snapshot.daily_volumes or [],
        "source": snapshot.source,
        "basis": snapshot.basis,
        "periodLabel": snapshot.period_label,
        "isEstimated": snapshot.is_estimated,
    }


def _latest_keyword_saturation(keyword):
    try:
        snapshot = keyword.ai_saturation_snapshots.first()
    except Exception:
        snapshot = None
    if not snapshot:
        return None
    return {
        "saturationScore": snapshot.saturation_score,
        "aiOverviewPresent": snapshot.ai_overview_present,
        "aiOverviewQuality": snapshot.ai_overview_quality,
        "featuredSnippetPresent": snapshot.featured_snippet_present,
        "videoCarouselPresent": snapshot.video_carousel_present,
        "knowledgePanelPresent": snapshot.knowledge_panel_present,
        "hostilityScore": snapshot.hostility_score,
        "hostilityRecommendation": snapshot.hostility_recommendation,
        "serpFeatures": snapshot.serp_features or [],
    }


def _keyword_related_keywords(keyword, *, limit=6):
    related = []
    seen = {keyword.keyword_normalized}
    for value in _json_list(getattr(keyword, "related_keywords", None)):
        value = str(value or "").strip()
        normalized = value.lower().strip()
        if not value or normalized in seen:
            continue
        seen.add(normalized)
        related.append(value)
        if len(related) >= limit:
            return related
    try:
        memberships = keyword.cluster_memberships.all()
    except Exception:
        memberships = []
    for membership in memberships:
        try:
            member_keywords = membership.cluster.member_keywords.all()
        except Exception:
            member_keywords = []
        for member in member_keywords:
            member_keyword = getattr(member, "keyword", None)
            if member_keyword is None:
                continue
            normalized = getattr(member_keyword, "keyword_normalized", "") or member_keyword.keyword.lower().strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            related.append(member_keyword.keyword)
            if len(related) >= limit:
                return related
    return related


def _keyword_paa_questions(keyword, *, limit=4):
    try:
        questions = keyword.paa_questions.all()
    except Exception:
        questions = []
    return [
        {
            "question": question.question,
            "answerSnippet": question.answer_snippet,
            "depth": question.depth,
            "hasAiOverview": question.has_ai_overview,
        }
        for question in list(questions)[:limit]
    ]


_COVERAGE_MATCH_NOT_SUPPLIED = object()


def _keyword_is_available_for_topic_picker(
    keyword, *, include_written=False, coverage_memory=None, coverage_match=_COVERAGE_MATCH_NOT_SUPPLIED
):
    if include_written:
        return True
    if keyword.status in {KeywordStatus.WRITTEN, KeywordStatus.IN_PROGRESS, KeywordStatus.SKIPPED}:
        return False
    if keyword.written_article_id:
        return False
    if keyword.cooldown_until and keyword.cooldown_until > timezone.now():
        return False
    if coverage_memory and (
        coverage_match
        if coverage_match is not _COVERAGE_MATCH_NOT_SUPPLIED
        else match_covered_topic(keyword=keyword.keyword, memory=coverage_memory)
    ):
        return False
    return True


def _researched_titles(runs):
    """The titles that the last researches wrote, by search words. The row of a keyword itself holds none."""
    titles = {}
    for run in runs:
        result = run.result if isinstance(run.result, dict) else {}
        selection = result.get("selection")
        for topics in (selection.get("options") if isinstance(selection, dict) else None, result.get("all_opportunities")):
            for topic in topics if isinstance(topics, list) else []:
                title = " ".join(str(topic.get("suggested_title") or "").split()) if isinstance(topic, dict) else ""
                if title:
                    # The newest research comes first and keeps its word.
                    titles.setdefault(normalize_topic_feedback_keyword(topic.get("keyword")), title)
    return titles


def _words_without_titles_yet(organization, runs, titles):
    """The search words that a running topic research has stored. It writes their titles last: until then they are no topics to offer."""
    began = min((run.created_at for run in runs if run.workflow in DISCOVERY_WORKFLOWS and run.status in RUNNING_RUN_STATUSES
                 and run.created_at > timezone.now() - RESEARCH_WRITES_TITLES_WITHIN), default=None)
    if began is None:
        return set()
    stored = ResearchedKeyword.objects.filter(organization=organization, discovered_at__gte=began).values_list("keyword", flat=True)
    return {normalize_topic_feedback_keyword(keyword) for keyword in stored} - titles.keys()


def _was_looked_up(keyword):
    """Whether a research found numbers for these search words. Articles, and orders for them, keep theirs here too."""
    return bool(keyword.volume or keyword.opportunity_index or keyword.difficulty_source not in {"legacy_default", ""})


def _topic_candidate_from_keyword(keyword, title=""):
    looked_up = _was_looked_up(keyword)
    title = title or keyword.keyword[:1].upper() + keyword.keyword[1:]
    intent = str(keyword.intent or "").replace("_", " ").strip()
    difficulty_source = keyword.difficulty_source or "legacy_default"
    reason_parts = []
    if keyword.volume:
        reason_parts.append(f"{keyword.volume:,} monthly searches")
    difficulty = difficulty_metrics({"difficulty": keyword.difficulty, "difficulty_source": difficulty_source})
    if difficulty["difficultyStatus"] == "available":
        reason_parts.append(f"difficulty {keyword.difficulty}/100")
    else:
        reason_parts.append("difficulty unavailable")
    if intent:
        reason_parts.append(f"{intent} intent")
    reason = ". ".join(reason_parts) or "Recommended from stored topic research."
    written_article = keyword.written_article
    already_written = bool(keyword.status == KeywordStatus.WRITTEN or written_article)
    velocity = _latest_keyword_velocity(keyword)
    pillar_metadata = _keyword_pillar_metadata(keyword)
    return {
        "id": f"keyword:{keyword.id}",
        "keyword": keyword.keyword,
        "title": title,
        "reason": reason,
        "source": "researched_keyword",
        "intent": keyword.intent,
        "opportunityScore": keyword.opportunity_index if looked_up else None,
        "volume": keyword.volume if looked_up else None,
        "tier": keyword.tier,
        "status": keyword.status,
        "alreadyWritten": already_written,
        "writtenArticle": _serialize_written_article(written_article) if written_article else None,
        "velocity": velocity,
        "aiSaturation": _latest_keyword_saturation(keyword),
        "relatedKeywords": _keyword_related_keywords(keyword),
        "paaQuestions": _keyword_paa_questions(keyword),
        **topic_metric_payload({
            "difficulty": keyword.difficulty,
            "difficulty_source": difficulty_source,
            "monthly_searches": getattr(keyword, "monthly_searches", None),
            "velocity": velocity,
        }),
        **pillar_metadata,
    }


PILLAR_VISUALS = (
    {"iconKey": "brain", "colorKey": "green"},
    {"iconKey": "community", "colorKey": "purple"},
    {"iconKey": "rocket", "colorKey": "blue"},
    {"iconKey": "tools", "colorKey": "orange"},
)


def _pillar_visual(index):
    return PILLAR_VISUALS[index % len(PILLAR_VISUALS)]


def _pillar_slug(value, *, fallback="pillar"):
    slug = slugify(str(value or "").strip())
    return slug or fallback


def _pillar_title(value):
    value = str(value or "").strip()
    return value or "Content pillar"


def _keyword_pillar_metadata(keyword):
    try:
        memberships = list(keyword.cluster_memberships.all())
    except Exception:
        memberships = []
    membership = memberships[0] if memberships else None
    cluster = getattr(membership, "cluster", None)
    if not cluster:
        return {}
    pillar_keyword = _pillar_title(getattr(cluster, "pillar_keyword", ""))
    return {
        "pillarSlug": _pillar_slug(pillar_keyword, fallback=f"cluster-{getattr(cluster, 'cluster_id', 'pillar')}"),
        "pillarName": pillar_keyword,
        "pillarKeyword": pillar_keyword,
    }


def _pillar_strategy_entries(config):
    strategy = getattr(config, "pillar_strategy", None) or {}
    if not isinstance(strategy, dict):
        return []
    pillars = strategy.get("pillars")
    if not isinstance(pillars, list):
        return []
    return [pillar for pillar in pillars if isinstance(pillar, dict)]


def _pillar_strategy_lookup(config):
    lookup = {}
    for pillar in _pillar_strategy_entries(config):
        name = str(pillar.get("name") or pillar.get("title") or pillar.get("pillar") or "").strip()
        keyword = str(pillar.get("keyword") or pillar.get("pillar_keyword") or pillar.get("pillarKeyword") or name).strip()
        slug = _pillar_slug(pillar.get("slug") or keyword or name)
        metadata = {
            "name": name or keyword,
            "slug": slug,
            "description": str(pillar.get("description") or pillar.get("summary") or "").strip(),
            "raw": pillar,
        }
        for value in (slug, name, keyword):
            key = normalize_topic_feedback_keyword(value)
            if key:
                lookup[key] = metadata
    return lookup


def _pillar_strategy_topics(raw_pillar):
    for key in (
        "topicCandidates",
        "topic_candidates",
        "articleIdeas",
        "article_ideas",
        "topics",
        "keywords",
        "seedKeywords",
        "seed_keywords",
    ):
        value = raw_pillar.get(key)
        if isinstance(value, list):
            return value
    return []


def _derive_pillar_description(name, candidates):
    related = [
        str(candidate.get("keyword") or candidate.get("title") or "").strip()
        for candidate in candidates[:3]
        if str(candidate.get("keyword") or candidate.get("title") or "").strip()
    ]
    if related:
        if len(related) == 1:
            return f"Educational content about {related[0]} and related topics."
        return f"Educational content about {', '.join(related[:-1])}, and {related[-1]}."
    return f"Article ideas and search demand around {name}."


def _topic_candidate_from_strategy_topic(raw_topic, *, pillar_slug, pillar_name, pillar_keyword, index):
    if isinstance(raw_topic, dict):
        keyword = str(
            raw_topic.get("keyword")
            or raw_topic.get("targetKeyword")
            or raw_topic.get("target_keyword")
            or raw_topic.get("title")
            or raw_topic.get("angle")
            or ""
        ).strip()
        title = str(raw_topic.get("title") or raw_topic.get("angle") or keyword).strip() or keyword
        reason = str(raw_topic.get("reason") or raw_topic.get("summary") or "Suggested from stored pillar strategy.").strip()
        candidate = {
            "id": str(raw_topic.get("id") or f"pillar:{pillar_slug}:{index}"),
            "keyword": keyword or title,
            "title": title or keyword,
            "reason": reason,
            "source": "pillar_strategy",
            "status": "pending",
            "alreadyWritten": False,
            "volume": raw_topic.get("volume"),
            "difficulty": raw_topic.get("difficulty"),
            "opportunityScore": raw_topic.get("opportunityScore") or raw_topic.get("opportunity_score"),
        }
    else:
        keyword = str(raw_topic or "").strip()
        candidate = {
            "id": f"pillar:{pillar_slug}:{index}",
            "keyword": keyword,
            "title": keyword,
            "reason": "Suggested from stored pillar strategy.",
            "source": "pillar_strategy",
            "status": "pending",
            "alreadyWritten": False,
        }
    if not candidate["keyword"] and not candidate["title"]:
        return None
    return {
        **candidate,
        "pillarSlug": pillar_slug,
        "pillarName": pillar_name,
        "pillarKeyword": pillar_keyword,
    }


def _topic_candidate_id_part(value, *, fallback="topic") -> str:
    normalized = slugify(str(value or "").strip()).strip("-")
    return normalized or fallback


def _stable_topic_candidate_id(candidate, *, namespace="topic") -> str:
    namespace_part = _topic_candidate_id_part(namespace)
    keyword_part = _topic_candidate_id_part(candidate.get("keyword") or candidate.get("title"))
    source_run_id = str(candidate.get("sourceRunId") or candidate.get("source_run_id") or "").strip()
    raw_id = str(candidate.get("rawCandidateId") or candidate.get("raw_candidate_id") or candidate.get("id") or "").strip()
    if raw_id.startswith(f"{namespace_part}:"):
        return raw_id
    if source_run_id:
        return f"{namespace_part}:run:{_topic_candidate_id_part(source_run_id, fallback='source')}:{keyword_part}"
    if raw_id:
        return f"{namespace_part}:{_topic_candidate_id_part(raw_id, fallback='candidate')}:{keyword_part}"
    return f"{namespace_part}:{_topic_candidate_id_part(candidate.get('source'), fallback='candidate')}:{keyword_part}"


def _canonicalize_topic_candidate_ids(candidates, *, namespace="topic"):
    seen = {}
    canonical = []
    for candidate in candidates or []:
        if not isinstance(candidate, dict):
            continue
        raw_id = str(candidate.get("rawCandidateId") or candidate.get("raw_candidate_id") or candidate.get("id") or "").strip()
        next_candidate = {**candidate, "rawCandidateId": raw_id}
        stable_id = _stable_topic_candidate_id(next_candidate, namespace=namespace)
        seen_count = seen.get(stable_id, 0) + 1
        seen[stable_id] = seen_count
        next_candidate["id"] = stable_id if seen_count == 1 else f"{stable_id}:{seen_count}"
        canonical.append(next_candidate)
    return canonical


def _canonicalize_topic_pillars(pillars):
    canonical_pillars = []
    for pillar in pillars or []:
        if not isinstance(pillar, dict):
            continue
        slug = str(pillar.get("slug") or pillar.get("id") or "pillar").strip()
        canonical_pillars.append(
            {
                **pillar,
                "topicCandidates": _canonicalize_topic_candidate_ids(
                    pillar.get("topicCandidates") or [],
                    namespace=f"pillar:{slug}",
                ),
            }
        )
    return canonical_pillars


def _topic_pillars_from_strategy(config, *, compact=False, each_once=False):
    pillars = []
    candidate_limit = 8 if compact else 30
    for index, raw_pillar in enumerate(_pillar_strategy_entries(config)):
        name = _pillar_title(raw_pillar.get("name") or raw_pillar.get("title") or raw_pillar.get("pillar"))
        pillar_keyword = _pillar_title(raw_pillar.get("keyword") or raw_pillar.get("pillar_keyword") or raw_pillar.get("pillarKeyword") or name)
        slug = _pillar_slug(raw_pillar.get("slug") or pillar_keyword or name, fallback=f"pillar-{index + 1}")
        candidates = [
            candidate
            for candidate in (
                _topic_candidate_from_strategy_topic(
                    topic,
                    pillar_slug=slug,
                    pillar_name=name,
                    pillar_keyword=pillar_keyword,
                    index=topic_index,
                )
                for topic_index, topic in enumerate(_pillar_strategy_topics(raw_pillar), start=1)
            )
            if candidate
        ]
        if each_once:
            candidates = each_topic_once(candidates)
        visual = _pillar_visual(index)
        description = str(raw_pillar.get("description") or raw_pillar.get("summary") or "").strip()
        pillars.append(
            {
                "id": str(raw_pillar.get("id") or f"pillar-strategy:{slug}"),
                "slug": slug,
                "name": name,
                "description": description or _derive_pillar_description(name, candidates),
                "ideaCount": len(candidates),
                "iconKey": visual["iconKey"],
                "colorKey": visual["colorKey"],
                "source": "pillar_strategy",
                "topicCandidates": candidates[:candidate_limit],
            }
        )
    return pillars


def _topic_pillars_from_clusters(
    organization, config, *, declined_keyword_keys=None, coverage_memory=None, compact=False, titles=None, each_once=False
):
    declined_keyword_keys = declined_keyword_keys or set()
    titles = titles or {}
    if coverage_memory is None:
        coverage_memory = build_topic_coverage_memory(organization)
    strategy_lookup = _pillar_strategy_lookup(config)
    candidate_limit = 8 if compact else 30
    memberships_queryset = (
        ClusterMembership.objects.select_related("keyword")
        .prefetch_related(
            Prefetch("keyword__velocity_snapshots", queryset=KeywordVelocity.objects.order_by("-captured_at")),
            Prefetch("keyword__ai_saturation_snapshots", queryset=AISaturation.objects.order_by("-captured_at")),
            Prefetch("keyword__paa_questions", queryset=PAQuestion.objects.order_by("depth", "order")),
            Prefetch(
                "keyword__cluster_memberships",
                queryset=ClusterMembership.objects.select_related("cluster"),
            ),
        )
        .order_by("-is_pillar", "-keyword__opportunity_index", "-keyword__volume", "keyword__keyword")
    )
    clusters = (
        SemanticCluster.objects.filter(organization=organization)
        .prefetch_related(Prefetch("member_keywords", queryset=memberships_queryset))
        .order_by("-total_volume", "pillar_keyword")
    )
    pillars = []
    for cluster in clusters:
        pillar_keyword = _pillar_title(cluster.pillar_keyword)
        cluster_slug = _pillar_slug(pillar_keyword, fallback=f"cluster-{cluster.cluster_id}")
        strategy_metadata = (
            strategy_lookup.get(normalize_topic_feedback_keyword(cluster_slug))
            or strategy_lookup.get(normalize_topic_feedback_keyword(pillar_keyword))
            or {}
        )
        slug = strategy_metadata.get("slug") or cluster_slug
        name = strategy_metadata.get("name") or pillar_keyword
        description = strategy_metadata.get("description") or ""
        seen_keywords = set()
        candidates = []
        for membership in cluster.member_keywords.all():
            keyword = membership.keyword
            keyword_key = normalize_topic_feedback_keyword(keyword.keyword)
            if not keyword_key or keyword_key in seen_keywords or keyword_key in declined_keyword_keys:
                continue
            seen_keywords.add(keyword_key)
            coverage_match = match_covered_topic(keyword=keyword.keyword, memory=coverage_memory)
            if not _keyword_is_available_for_topic_picker(
                keyword, coverage_memory=coverage_memory, coverage_match=coverage_match
            ):
                continue
            candidate = _apply_topic_coverage_to_candidate(
                _topic_candidate_from_keyword(keyword, titles.get(keyword_key)), coverage_match
            )
            candidates.append(
                {
                    **candidate,
                    "pillarSlug": slug,
                    "pillarName": name,
                    "pillarKeyword": pillar_keyword,
                }
            )
        if not candidates:
            continue
        if each_once:
            candidates = each_topic_once(candidates)
        visual = _pillar_visual(len(pillars))
        pillars.append(
            {
                "id": f"semantic-cluster:{cluster.id}",
                "slug": slug,
                "name": name,
                "description": description or _derive_pillar_description(name, candidates),
                "ideaCount": len(candidates),
                "iconKey": visual["iconKey"],
                "colorKey": visual["colorKey"],
                "source": "semantic_cluster",
                "topicCandidates": candidates[:candidate_limit],
            }
        )
    return pillars


def _content_islands_enabled():
    return bool(getattr(settings, "CONTENT_ISLANDS_ENABLED", False))


def _visible_islands_for_pillars(organization):
    memberships_queryset = (
        ContentIslandKeyword.objects.select_related("keyword", "keyword__written_article")
        .prefetch_related(
            Prefetch("keyword__velocity_snapshots", queryset=KeywordVelocity.objects.order_by("-captured_at")),
            Prefetch("keyword__ai_saturation_snapshots", queryset=AISaturation.objects.order_by("-captured_at")),
            Prefetch("keyword__paa_questions", queryset=PAQuestion.objects.order_by("depth", "order")),
            Prefetch(
                "keyword__cluster_memberships",
                queryset=ClusterMembership.objects.select_related("cluster"),
            ),
        )
        .order_by("-is_centroid", "-keyword__opportunity_index", "-keyword__volume", "keyword__keyword")
    )
    return (
        ContentIsland.objects.filter(organization=organization, status=ContentIslandStatus.VISIBLE)
        .prefetch_related(Prefetch("memberships", queryset=memberships_queryset))
        .order_by("-opportunity_score", "slug")
    )


def _topic_pillars_from_islands(
    organization, config, *, declined_keyword_keys=None, coverage_memory=None, compact=False, titles=None, each_once=False
):
    declined_keyword_keys = declined_keyword_keys or set()
    titles = titles or {}
    if coverage_memory is None:
        coverage_memory = build_topic_coverage_memory(organization)
    candidate_limit = 8 if compact else 30
    pillars = []
    for island in _visible_islands_for_pillars(organization):
        seen_keywords = set()
        candidates = []
        for membership in island.memberships.all():
            keyword = membership.keyword
            keyword_key = normalize_topic_feedback_keyword(keyword.keyword)
            if not keyword_key or keyword_key in seen_keywords or keyword_key in declined_keyword_keys:
                continue
            seen_keywords.add(keyword_key)
            coverage_match = match_covered_topic(keyword=keyword.keyword, memory=coverage_memory)
            if not _keyword_is_available_for_topic_picker(
                keyword, coverage_memory=coverage_memory, coverage_match=coverage_match
            ):
                continue
            candidate = _apply_topic_coverage_to_candidate(
                _topic_candidate_from_keyword(keyword, titles.get(keyword_key)), coverage_match
            )
            candidates.append(
                {
                    **candidate,
                    "pillarSlug": island.slug,
                    "pillarName": island.name,
                    "pillarKeyword": island.pillar_keyword,
                }
            )
        if each_once:
            candidates = each_topic_once(candidates)
        # Unlike the cluster path, an island with zero available candidates is still
        # emitted: the discovery route action resolves a clicked graph node's slug
        # against topicPillars, so a missing entry makes Generate fail outright.
        pillars.append(
            {
                "id": f"island:{island.slug}",
                "slug": island.slug,
                "name": island.name,
                "description": island.description or _derive_pillar_description(island.name, candidates),
                "ideaCount": len(candidates),
                "iconKey": island.icon_key,
                "colorKey": island.color_key,
                "source": "content_island",
                "pillarKeyword": island.pillar_keyword,
                "topicCandidates": candidates[:candidate_limit],
            }
        )
    return pillars


def _topic_pillars_for_bootstrap(
    organization, config, *, declined_keyword_keys=None, coverage_memory=None, compact=False, titles=None, each_once=False
):
    if _content_islands_enabled():
        island_pillars = _topic_pillars_from_islands(
            organization,
            config,
            declined_keyword_keys=declined_keyword_keys,
            coverage_memory=coverage_memory,
            compact=compact,
            titles=titles,
            each_once=each_once,
        )
        if island_pillars:
            return island_pillars
    cluster_pillars = _topic_pillars_from_clusters(
        organization,
        config,
        declined_keyword_keys=declined_keyword_keys,
        coverage_memory=coverage_memory,
        compact=compact,
        titles=titles,
        each_once=each_once,
    )
    fallback_pillars = cluster_pillars or _topic_pillars_from_strategy(
        config, compact=compact, each_once=each_once)
    # User-created themes remain available even when the automatic graph is off.
    from .custom_islands import custom_island_pillar
    manual_pillars = [custom_island_pillar(island) for island in ContentIsland.objects.filter(
        organization=organization, origin="manual", status=ContentIslandStatus.VISIBLE,
    )]
    manual_slugs = {pillar["slug"] for pillar in manual_pillars}
    return manual_pillars + [pillar for pillar in fallback_pillars if pillar["slug"] not in manual_slugs]


def _island_graph_for_bootstrap(organization, topic_pillars):
    """Nodes + edges for the founder-facing island graph, or None when there is none.

    Emitted in both the full and the summary bootstrap view (the dashboard loader only
    ever asks for the summary), and deliberately lean: no embeddings, no snapshots, no
    candidates. ``ideaCount`` is read off the pillar the same island produced so the
    graph and the topic list can never disagree.
    """
    if not _content_islands_enabled():
        return None
    islands = list(
        ContentIsland.objects.filter(
            organization=organization, status=ContentIslandStatus.VISIBLE
        ).select_related("region").order_by("-opportunity_score", "slug")
    )
    if not islands:
        return None
    visible_slugs = {island.slug for island in islands}
    edges = [
        edge
        for edge in ContentIslandEdge.objects.filter(organization=organization)
        .select_related("island_a", "island_b")
        .order_by("-similarity", "island_a__slug", "island_b__slug")
        if edge.island_a.slug in visible_slugs and edge.island_b.slug in visible_slugs
    ]
    idea_counts = {
        str(pillar.get("slug") or ""): int(pillar.get("ideaCount") or 0)
        for pillar in topic_pillars or []
        if isinstance(pillar, dict)
    }
    return ContentIslandGraphSerializer(
        {
            "updated_at": max((island.updated_at for island in islands), default=None),
            "emerging_count": ContentIsland.objects.filter(
                organization=organization, status=ContentIslandStatus.EMERGING
            ).count(),
            "islands": islands,
            "edges": edges,
        },
        context={"idea_counts": idea_counts},
    ).data


def _serialize_topic_coverage_match(match):
    if not match:
        return None
    article = match.article
    keyword = match.keyword
    return {
        "source": match.source,
        "reason": match.reason,
        "matchType": match.match_type,
        "similarity": match.similarity,
        "keyword": keyword.keyword if keyword else match.record.text,
        "status": keyword.status if keyword else None,
        "writtenArticle": _serialize_written_article(article) if article else None,
    }


def _apply_topic_coverage_to_candidate(candidate, match):
    if not match:
        return candidate
    covered_topic = _serialize_topic_coverage_match(match)
    article = match.article
    return {
        **candidate,
        "alreadyWritten": bool(candidate.get("alreadyWritten") or article),
        "writtenArticle": candidate.get("writtenArticle") or (_serialize_written_article(article) if article else None),
        "coveredTopic": covered_topic,
    }


def _stored_keyword_topic_candidates(
    organization,
    *,
    include_written=False,
    limit=50,
    declined_keyword_keys=None,
    coverage_memory=None,
    titles=None,
    each_once=False,
):
    declined_keyword_keys = declined_keyword_keys or set()
    if coverage_memory is None:
        coverage_memory = build_topic_coverage_memory(organization)
    fetch_limit = max(limit * 4, limit)
    keywords = (
        ResearchedKeyword.objects.filter(organization=organization)
        .select_related("written_article")
        .prefetch_related(
            Prefetch("velocity_snapshots", queryset=KeywordVelocity.objects.order_by("-captured_at")),
            Prefetch("ai_saturation_snapshots", queryset=AISaturation.objects.order_by("-captured_at")),
            Prefetch("paa_questions", queryset=PAQuestion.objects.order_by("depth", "order")),
            Prefetch(
                "cluster_memberships",
                queryset=ClusterMembership.objects.select_related("cluster").prefetch_related(
                    Prefetch(
                        "cluster__member_keywords",
                        queryset=ClusterMembership.objects.select_related("keyword").order_by(
                            "-keyword__opportunity_index",
                            "-keyword__volume",
                            "keyword__keyword",
                        ),
                    ),
                ),
            ),
        )
        .order_by("-opportunity_index", "-volume", "difficulty", "-metrics_updated_at")[:fetch_limit]
    )
    candidates = []
    said = SaidOnce() if each_once else None
    for keyword in keywords:
        if normalize_topic_feedback_keyword(keyword.keyword) in declined_keyword_keys:
            continue
        coverage_match = match_covered_topic(keyword=keyword.keyword, memory=coverage_memory)
        if not _keyword_is_available_for_topic_picker(
            keyword,
            include_written=include_written,
            coverage_memory=coverage_memory,
            coverage_match=coverage_match,
        ):
            continue
        if not include_written and not keyword.times_selected and not _was_looked_up(keyword):
            continue  # The writer's own words for an article that is gone: nobody chose or researched them as a topic.
        title = (titles or {}).get(normalize_topic_feedback_keyword(keyword.keyword))
        candidate = _topic_candidate_from_keyword(keyword, title)
        if said and not said.is_new(candidate):
            continue
        candidates.append(_apply_topic_coverage_to_candidate(candidate, coverage_match))
        if len(candidates) >= limit:
            break
    return candidates


def _normalize_keyword_memory(value) -> str:
    return normalize_topic_feedback_keyword(value)


def _serialize_written_article(article):
    return {
        "id": str(article.id),
        "title": article.title,
        "slug": article.slug,
        "keyword": article.primary_keyword,
        "audienceId": getattr(article, "audience_id", ""),
        "offerId": getattr(article, "offer_id", ""),
        "editorialSnapshot": getattr(article, "editorial_snapshot", None),
        "originalEditorialSnapshot": getattr(article, "original_editorial_snapshot", None),
        "editorialProvenanceStatus": getattr(article, "editorial_provenance_status", "unknown"),
        "articleUrl": article.article_url or "",
        "prUrl": article.pr_url or "",
        "prNumber": article.pr_number,
        "publishStatus": article.publish_status,
        "liveUrl": article.live_url or "",
        # `bucket` is "publishing" until the content is confirmed on origin's
        # default branch, then "published": the gate the recent list uses.
        "bucket": article_bucket(article),
        "onMain": bool(article.on_main_verified_at),
        "onMainAt": article.on_main_verified_at.isoformat() if article.on_main_verified_at else None,
        "mergeCommitSha": article.merge_commit_sha or "",
        # NOT "sourceRunId": on draft payloads that name means "lineage root".
        "runId": article.source_run_id or None,
        "writtenAt": article.published_at.isoformat() if article.published_at else article.created_at.isoformat(),
    }


def _written_topic_memory(organization, *, keyword_limit=None):
    keyword_qs = ResearchedKeyword.objects.filter(organization=organization).select_related("written_article")
    if keyword_limit:
        keyword_qs = keyword_qs.order_by("-metrics_updated_at")[:keyword_limit]
    keywords = {keyword.keyword_normalized: keyword for keyword in keyword_qs}
    articles = list(current_articles(organization).order_by("-created_at")[:50])
    written_by_keyword = {
        _normalize_keyword_memory(article.primary_keyword): article
        for article in articles
        if _normalize_keyword_memory(article.primary_keyword)
    }
    written_by_slug = {article.slug: article for article in articles if article.slug}
    return {
        "keywords": keywords,
        "written_by_keyword": written_by_keyword,
        "written_by_slug": written_by_slug,
        "recent_articles": articles,
    }


def _candidate_written_article(candidate, memory):
    keyword_key = _normalize_keyword_memory(candidate.get("keyword"))
    title_slug = slugify(str(candidate.get("title") or ""))
    keyword = memory["keywords"].get(keyword_key)
    if keyword and (keyword.status == KeywordStatus.WRITTEN or keyword.written_article_id):
        return keyword.written_article
    return memory["written_by_keyword"].get(keyword_key) or memory["written_by_slug"].get(title_slug)


def _enrich_topic_candidates(
    organization,
    candidates,
    *,
    include_written=False,
    declined_keyword_keys=None,
    coverage_memory=None,
    written_memory=None,
    asked=False,
):
    """What each topic is worth now. ``asked`` is for a search that a founder started: an old skip doesn't count there."""
    declined_keyword_keys = declined_keyword_keys or set()
    if written_memory is None:
        written_memory = _written_topic_memory(organization)
    if coverage_memory is None:
        coverage_memory = build_topic_coverage_memory(organization, skips=not asked)
    passed_over = set() if asked else {KeywordStatus.SKIPPED}
    enriched = []
    for candidate in candidates:
        keyword_key = _normalize_keyword_memory(candidate.get("keyword"))
        if keyword_key in declined_keyword_keys:
            continue
        keyword = written_memory["keywords"].get(keyword_key)
        written_article = _candidate_written_article(candidate, written_memory)
        coverage_match = match_covered_topic(
            keyword=candidate.get("keyword") or "",
            title=candidate.get("title") or "",
            memory=coverage_memory,
        )
        if coverage_match and coverage_match.article and not written_article:
            written_article = coverage_match.article
        already_written = bool(written_article or (keyword and keyword.status == KeywordStatus.WRITTEN))
        unavailable = bool(
            not include_written
            and (
                bool(
                    keyword
                    and (
                        keyword.status in {KeywordStatus.IN_PROGRESS, *passed_over}
                        or (not asked and keyword.cooldown_until and keyword.cooldown_until > timezone.now())
                    )
                )
                or bool(coverage_match)
            )
        )
        status_now = keyword.status if keyword and not (asked and keyword.status == KeywordStatus.SKIPPED) else KeywordStatus.PENDING
        enriched_candidate = _apply_topic_coverage_to_candidate({
            **candidate,
            "status": KeywordStatus.WRITTEN if already_written else status_now,
            "alreadyWritten": already_written,
            "writtenArticle": _serialize_written_article(written_article) if written_article else None,
        }, coverage_match)
        if include_written or (not already_written and not unavailable):
            enriched.append(enriched_candidate)
    return enriched


def _prefer_topic_difficulty(existing, candidate):
    old = difficulty_metrics(existing)
    new = difficulty_metrics(candidate)
    preferred = old if old["difficultyStatus"] == "available" else new
    if old["difficultyStatus"] == new["difficultyStatus"] == "available":
        checked = []
        for item in (existing, candidate):
            try:
                timestamp = parse_datetime(str(value_for(item, "metricsCheckedAt", "metrics_checked_at", default="")))
            except (TypeError, ValueError):
                timestamp = None
            checked.append(timestamp if timestamp and timezone.is_aware(timestamp) else None)
        # Search-history observation dates are not difficulty measurement dates.
        # Without comparable lookup times retain the first verified result.
        if all(checked) and checked[1] > checked[0]:
            preferred = new
    return preferred["difficulty"], preferred["difficultySource"]


def _topic_candidate_passes_dashboard_quality(candidate):
    difficulty = _safe_number(candidate.get("difficulty"), default=0)
    volume = _safe_number(candidate.get("volume"), default=0)
    opportunity_score = _safe_number(candidate.get("opportunityScore") or candidate.get("opportunity_score"), default=0)
    return difficulty <= 50 and (volume >= 50 or opportunity_score >= 500)


def _is_custom_topic_run(run):
    """True for a user-initiated custom-idea discovery run (free-form title/keyword),
    as opposed to a content-island run or an automated daily-discovery run."""
    request = getattr(run, "run_request", None) or {}
    has_custom_idea = any(
        str(request.get(key) or "").strip()
        for key in ("custom_topic_title", "customTopicTitle", "custom_topic_keyword", "customTopicKeyword")
    )
    # _content_island_metadata_from_mapping always returns the pillar* keys (values
    # are None when absent), so test the values rather than the dict's truthiness.
    has_island = any(_content_island_metadata_from_mapping(request).values())
    return has_custom_idea and not has_island


def _apply_content_island_metadata(candidate, metadata):
    if not metadata:
        return candidate
    enriched = dict(candidate)
    for key, value in metadata.items():
        if value and not enriched.get(key):
            enriched[key] = value
    return enriched


def _candidate_has_content_island_metadata(candidate):
    return any(candidate.get(key) for key in CONTENT_ISLAND_METADATA_KEYS)


def _candidate_non_empty_items(candidate):
    return {
        item_key: item_value
        for item_key, item_value in candidate.items()
        if item_value not in (None, "", [])
    }


def _prefer_numeric_metric(existing, candidate, key):
    existing_value = existing.get(key)
    candidate_value = candidate.get(key)
    if existing_value in (None, ""):
        return candidate_value
    if candidate_value in (None, ""):
        return existing_value
    return existing_value if _safe_number(existing_value) >= _safe_number(candidate_value) else candidate_value


def _merge_topic_candidate(existing, candidate, *, preferred_source_run_id=None):
    difficulty, difficulty_source = _prefer_topic_difficulty(existing, candidate)
    existing_has_island = _candidate_has_content_island_metadata(existing)
    candidate_has_island = _candidate_has_content_island_metadata(candidate)
    existing_is_run_candidate = bool(existing.get("sourceRunId"))
    candidate_is_run_candidate = bool(candidate.get("sourceRunId"))
    candidate_values = _candidate_non_empty_items(candidate)

    if preferred_source_run_id and existing.get("sourceRunId") == preferred_source_run_id:
        merged = dict(existing)
    elif preferred_source_run_id and candidate.get("sourceRunId") == preferred_source_run_id:
        merged = dict(candidate)
    elif existing_has_island and not candidate_has_island:
        merged = {**candidate_values, **existing}
    elif existing_has_island and candidate_has_island:
        merged = {**candidate_values, **existing}
    elif candidate_has_island and not existing_has_island:
        merged = {**existing, **candidate_values}
    elif existing_is_run_candidate and not candidate_is_run_candidate:
        merged = {**candidate_values, **existing}
    else:
        merged = {**existing, **candidate_values}

    merged.update(
        {
            "volume": _prefer_numeric_metric(existing, candidate, "volume"),
            "difficulty": difficulty,
            "difficultySource": difficulty_source,
            "opportunityScore": _prefer_numeric_metric(existing, candidate, "opportunityScore"),
            "alreadyWritten": bool(existing.get("alreadyWritten") or candidate.get("alreadyWritten")),
            "writtenArticle": existing.get("writtenArticle") or candidate.get("writtenArticle"),
        }
    )
    merged.update(difficulty_metrics(merged))
    # Preserve each trend as a bundle. Mixing an option's AI trend with a
    # stored Google-volume chart gives a convincing but incorrect direction.
    existing_metrics = topic_metric_payload(existing)
    candidate_metrics = topic_metric_payload(candidate)
    old_recency = metric_history_recency(existing_metrics)
    new_recency = metric_history_recency(candidate_metrics)
    use_candidate_metrics = bool(candidate_metrics["monthlySearches"]) and (
        new_recency > old_recency or (
            new_recency == old_recency and candidate.get("source") == "researched_keyword"
        )
    )
    selected_metrics = candidate_metrics if use_candidate_metrics else existing_metrics
    if selected_metrics["monthlySearches"]:
        selected_candidate, fallback_candidate = (candidate, existing) if use_candidate_metrics else (existing, candidate)
        measured_volume = finite_number(selected_candidate.get("volume"))
        if measured_volume is None or measured_volume < 0:
            measured_volume = finite_number(fallback_candidate.get("volume"))
        merged["volume"] = measured_volume if measured_volume is not None and measured_volume >= 0 else None
    for key, value in selected_metrics.items():
        if not key.startswith("difficulty"):
            merged[key] = value
    if all(existing_metrics[key] == selected_metrics[key] for key in ("monthlySearches", "trendSource", "trendBasis")):
        # The exact same run observations can supply provenance that the
        # historical keyword table has no dedicated column for.
        for key in ("trendCountry", "trendLanguage", "trendReason", "metricsCheckedAt", "trendLastUpdatedAt"):
            if not merged.get(key):
                merged[key] = existing_metrics.get(key)
    merged["velocity"] = candidate.get("velocity") if use_candidate_metrics else existing.get("velocity")
    return merged


def _topic_candidate_sort_key(candidate):
    return (
        -_safe_number(candidate.get("opportunityScore")),
        -_safe_number(candidate.get("volume")),
        _safe_number(candidate.get("difficulty"), default=100),
        str(candidate.get("keyword") or ""),
    )


def _topic_candidate_island_key(candidate):
    return str(candidate.get("pillarSlug") or "").strip()


def _balanced_topic_candidate_order(candidates, island_order):
    candidates = list(candidates)
    if not island_order:
        return sorted(candidates, key=_topic_candidate_sort_key)

    island_groups = {}
    fallback_candidates = []
    for candidate in candidates:
        island_key = _topic_candidate_island_key(candidate)
        if island_key and island_key in island_order:
            island_groups.setdefault(island_key, []).append(candidate)
        else:
            fallback_candidates.append(candidate)

    for island_key in island_groups:
        island_groups[island_key] = sorted(island_groups[island_key], key=_topic_candidate_sort_key)

    ordered_island_keys = sorted(island_groups, key=lambda key: (island_order.get(key, 9999), key))
    balanced = []
    while any(island_groups[key] for key in ordered_island_keys):
        for island_key in ordered_island_keys:
            if island_groups[island_key]:
                balanced.append(island_groups[island_key].pop(0))

    return balanced + sorted(fallback_candidates, key=_topic_candidate_sort_key)


def _topic_candidates_from_runs(
    runs,
    *,
    organization=None,
    include_written=False,
    limit=None,
    declined_keyword_keys=None,
    coverage_memory=None,
    written_memory=None,
    each_once=False,
    all_results=False,
):
    """The topics of these runs and of the research before them, best first. ``each_once`` leaves out what repeats another.

    ``all_results`` keeps the ones that few people search for, as the page of a search does.
    """
    run_candidates = []
    island_order = {}
    preferred_source_run_id = None
    for run in runs:
        if run.workflow not in DISCOVERY_WORKFLOWS:
            continue
        if run.status not in DISCOVERY_TOPIC_CANDIDATE_STATUSES:
            continue
        candidates = _extract_topic_candidates_from_result(run.result or {})
        if candidates:
            run_island_metadata = _content_island_metadata_from_mapping(run.run_request or {})
            for candidate in candidates:
                candidate["sourceRunId"] = candidate.get("sourceRunId") or run.run_id
                candidate.update(_apply_content_island_metadata(candidate, run_island_metadata))
            quality_candidates = [
                candidate
                for candidate in candidates
                if all_results or _topic_candidate_passes_dashboard_quality(candidate)
            ]
            # Custom-topic research is an explicit, user-requested run: if every
            # researched candidate falls below the dashboard quality bar, still
            # surface the single strongest one so the idea always yields a result.
            if not quality_candidates and _is_custom_topic_run(run):
                quality_candidates = [min(candidates, key=_topic_candidate_sort_key)]
            candidates = quality_candidates
        if candidates:
            if preferred_source_run_id is None and _is_custom_topic_run(run):
                # Runs arrive newest first. An explicitly researched idea must
                # remain selectable before the compact dashboard truncates it.
                preferred_source_run_id = run.run_id
            for candidate in candidates:
                island_key = _topic_candidate_island_key(candidate)
                if island_key and island_key not in island_order:
                    island_order[island_key] = len(island_order)
            run_candidates.extend(candidates)
    if organization is None:
        ordered_run_candidates = _balanced_topic_candidate_order(run_candidates, island_order)
        if preferred_source_run_id:
            ordered_run_candidates.sort(key=lambda item: item.get("sourceRunId") != preferred_source_run_id)
        return ordered_run_candidates[:limit] if limit else ordered_run_candidates

    declined_keyword_keys = declined_keyword_keys or set()
    stored_candidates = _stored_keyword_topic_candidates(
        organization,
        include_written=include_written,
        limit=limit or 50,
        declined_keyword_keys=declined_keyword_keys,
        coverage_memory=coverage_memory,
        titles=_researched_titles(runs),
        each_once=each_once,
    )
    enriched_run_candidates = _enrich_topic_candidates(
        organization,
        run_candidates,
        include_written=include_written,
        declined_keyword_keys=declined_keyword_keys,
        coverage_memory=coverage_memory,
        written_memory=written_memory,
    )
    merged = {}
    for candidate in [*enriched_run_candidates, *stored_candidates]:
        key = _normalize_keyword_memory(candidate.get("keyword"))
        if not key:
            continue
        existing = merged.get(key)
        if existing:
            merged[key] = _merge_topic_candidate(existing, candidate,
                preferred_source_run_id=preferred_source_run_id)
        else:
            merged[key] = candidate

    sorted_candidates = _balanced_topic_candidate_order(merged.values(), island_order)
    if preferred_source_run_id:
        sorted_candidates.sort(key=lambda item: item.get("sourceRunId") != preferred_source_run_id)
    if each_once:
        sorted_candidates = each_topic_once(sorted_candidates)
    return sorted_candidates[:limit] if limit else sorted_candidates


def _written_article_rank(article):
    # Canonical row for a topic: a published (on-main / live) row outranks an
    # in-flight one; ties break to the most recently created.
    bucket_rank = 1 if article_bucket(article) == "published" else 0
    return (bucket_rank, article.created_at)


def _collapse_written_articles_by_topic(articles):
    """Deduplicate stable article identities without collapsing shared keywords.

    Separate reader tasks can produce separate articles for the same keyword.
    A slug-changing revision retains its article/analytics identity.
    """
    best_by_topic = {}
    order = []
    for article in articles:
        key = str(getattr(article, "analytics_id", None) or article.id)
        current = best_by_topic.get(key)
        if current is None:
            best_by_topic[key] = article
            order.append(key)
        elif _written_article_rank(article) > _written_article_rank(current):
            best_by_topic[key] = article
    return [best_by_topic[key] for key in order]


def _recent_written_topics(organization, *, limit=8):
    # Pull a wider window so topic-collapsing (dropping stale duplicate rows left
    # by slug changes) still yields up to `limit` cards.
    articles = _collapse_written_articles_by_topic(
        list(
            shown_articles(organization)
            .order_by("-created_at")[: max(limit * 5, 40)]
        )
    )[:limit]
    return [_serialize_written_article(article) for article in articles]


def _written_article_identity_keys(organization):
    keys = {"slugs": set(), "keywords": set(), "analytics_ids": set(), "run_ids": set()}
    for article in WrittenArticle.objects.filter(organization=organization).only("slug", "primary_keyword", "title", "analytics_id", "source_run_id")[:500]:
        keys["analytics_ids"].add(str(article.analytics_id))
        if article.source_run_id:
            keys["run_ids"].add(article.source_run_id)
        slug = slugify(str(article.slug or article.title or ""))
        keyword = _normalize_keyword_memory(article.primary_keyword)
        title_slug = slugify(str(article.title or ""))
        if slug:
            keys["slugs"].add(slug)
        if title_slug:
            keys["slugs"].add(title_slug)
        if keyword:
            keys["keywords"].add(keyword)
    return keys


def _article_draft_title_keyword(run):
    run_request = _run_mapping(run.run_request)
    result = _run_mapping(run.result)
    package = _content_package_from_run(run) or {}
    title = str(
        package.get("title")
        or run_request.get("custom_title")
        or run_request.get("customTitle")
        or run_request.get("selected_title")
        or run_request.get("selectedTitle")
        or run_request.get("topic")
        or result.get("title")
        or result.get("topic")
        or ""
    ).strip()
    keyword = str(
        package.get("targetKeyword")
        or run_request.get("target_keyword")
        or run_request.get("targetKeyword")
        or run_request.get("keyword")
        or result.get("target_keyword")
        or result.get("targetKeyword")
        or title
        or ""
    ).strip()
    if not title and keyword:
        title = keyword
    return title, keyword


def _article_draft_matches_written(run, written_keys):
    request = _run_mapping(run.run_request)
    if request.get("editorial_brief") or request.get("editorialBrief"):
        analytics_id = str(request.get("analytics_article_id") or request.get("analyticsArticleId") or "")
        return run.run_id in written_keys.get("run_ids", set()) or bool(analytics_id and analytics_id in written_keys.get("analytics_ids", set()))
    title, keyword = _article_draft_title_keyword(run)
    package = _content_package_from_run(run) or {}
    slugs = written_keys.get("slugs") or set()
    keywords = written_keys.get("keywords") or set()
    candidate_slugs = {
        slugify(str(package.get("slug") or "")),
        slugify(title),
    }
    candidate_keywords = {_normalize_keyword_memory(keyword), _normalize_keyword_memory(title)}
    return bool(
        any(candidate for candidate in candidate_slugs if candidate and candidate in slugs)
        or any(candidate for candidate in candidate_keywords if candidate and candidate in keywords)
    )


def _article_draft_stage_label(run):
    status_value = str(run.status or "").strip()
    current_step = str(run.current_step or "").strip().lower()
    if status_value in FAILED_RUN_STATUSES:
        return "Needs attention"
    if status_value == ContentFactoryRunStatus.COMPLETED:
        return "Ready for review"
    if current_step.startswith(("discover_", "collect_research", "research")):
        return "Researching"
    if current_step.startswith(("plan_", "draft_", "ground_", "assemble")):
        return "Writing draft"
    if "image" in current_step:
        return "Preparing assets"
    if status_value in RUNNING_RUN_STATUSES:
        return "In progress"
    return "Draft"


def _serialize_article_draft(run, *, written_keys):
    if hidden_by_draft_delete(run.status, run.result):
        # A finished attempt kept when the owner deleted its draft card.
        return None
    # Once a topic has a WrittenArticle it lives in "recent articles", so it must
    # not also appear as a draft. Actively-running runs stay visible so genuinely
    # in-flight work is never hidden.
    if run.status not in RUNNING_RUN_STATUSES and _article_draft_matches_written(run, written_keys):
        return None

    title, keyword = _article_draft_title_keyword(run)
    from founder_articles import runs as saved_articles, unwritten
    order = unwritten.ordered(run)
    run, article = saved_articles.shown(run)
    title = article.document["title"] if article else title
    stopped = run.status in FAILED_RUN_STATUSES
    return {
        "runId": run.run_id,
        "sourceRunId": _run_source_run_id(run) or None,
        "workflow": run.workflow,
        "status": run.status,
        "title": title or keyword or "Untitled article draft",
        "targetKeyword": keyword or title or "",
        "stageLabel": _article_draft_stage_label(run),
        "actionKind": "review" if stopped else "continue",
        "actionLabel": "Review issue" if stopped else "Continue",
        "updatedAt": run.updated_at.isoformat() if run.updated_at else None,
        "createdAt": run.created_at.isoformat() if run.created_at else None,
        **({"order": order} if order else {}),
    }


def _article_draft_run_window(organization, *, scan_limit, loaded_runs=None):
    """Reuse only identical request-owned versions, preserving the whole draft window."""
    rows = ContentFactoryRun.objects.filter(domain=organization.domain, workflow__in=ARTICLE_WORKFLOWS, run_request__saved_article=True).exclude(
        status=ContentFactoryRunStatus.CANCELLED).order_by("-updated_at")
    def full(query):
        # These cards need result/request/acceptance fields; do not replace them
        # with an incomplete JSON allowlist.
        return list(query.defer("verification_summary", "step_order").prefetch_related("steps"))
    if loaded_runs is None:
        owned = full(rows[:scan_limit])
        return owned, owned
    identities = list(rows.values_list("pk", "updated_at")[:scan_limit])
    versions = dict(identities)
    available = {run.pk: run for run in loaded_runs if getattr(run, "pk", None) in versions
        and run.updated_at == versions[run.pk] and run.domain == organization.domain
        and run.workflow in ARTICLE_WORKFLOWS and run.status != ContentFactoryRunStatus.CANCELLED}
    missing = [identifier for identifier, _ in identities if identifier not in available]
    owned = full(rows.filter(pk__in=missing)) if missing else []
    available.update({run.pk: run for run in owned})
    return [available[identifier] for identifier, _ in identities if identifier in available], owned


def _recent_article_drafts(organization, *, limit=8, scan_limit=50, loaded_runs=None):
    written_keys = _written_article_identity_keys(organization)
    runs, owned = _article_draft_run_window(organization, scan_limit=scan_limit, loaded_runs=loaded_runs)
    try:
        return _article_draft_cards(runs, written_keys=written_keys, limit=limit)
    finally:
        from .bootstrap_run_lifetime import release_projection_runs
        release_projection_runs(owned)


def _article_draft_cards(runs, *, written_keys, limit):
    drafts = []
    seen = set()
    # Collapse every attempt at a topic into one card. Edits, failed publishes,
    # restarts (which deliberately start a fresh run with no source_run_id) and
    # independent regenerations of the same keyword are one job, keyed by the topic
    # job key (normalized keyword; lineage root only as a fallback for keyword-less
    # runs). Runs are ordered newest-first, so the first attempt kept per job is
    # the most-recently-updated representative.
    source_map = {run.run_id: _run_source_run_id(run) for run in runs}
    keyword_by_root = _article_draft_keyword_by_root(runs, source_map)
    for run in runs:
        draft = _serialize_article_draft(run, written_keys=written_keys)
        if not draft:
            continue
        job_key = _article_draft_job_key(run, source_map, keyword_by_root)
        if job_key in seen:
            continue
        seen.add(job_key)
        # Carry the resolved lineage root as the card's sourceRunId (informational
        # lineage pointer, no longer the dedup key); null when this IS the root.
        root_run_id = _resolve_article_root_run_id(run.run_id, source_map)
        draft["sourceRunId"] = root_run_id if root_run_id != run.run_id else None
        drafts.append(draft)
        if len(drafts) >= limit:
            break
    return drafts


def _article_generation_history_exists(organization, latest_runs=None):
    """Whether this startup has an article, or a run that packaged one."""
    if WrittenArticle.objects.filter(organization=organization).exists():
        return True
    return any(
        run.workflow in ARTICLE_WORKFLOWS and run.status == ContentFactoryRunStatus.COMPLETED and _content_package_from_run(run)
        for run in latest_runs or []
    )


def _mark_keyword_in_progress(organization, keyword_text: str):
    keyword_text = str(keyword_text or "").strip()
    if not keyword_text:
        return None
    keyword, _created = ResearchedKeyword.objects.get_or_create(
        organization=organization,
        keyword_normalized=_normalize_keyword_memory(keyword_text),
        defaults={"keyword": keyword_text, "status": KeywordStatus.IN_PROGRESS},
    )
    keyword_update_fields = []
    if keyword.keyword != keyword_text:
        keyword.keyword = keyword_text
        keyword_update_fields.append("keyword")
    if keyword.status not in {KeywordStatus.WRITTEN, KeywordStatus.IN_PROGRESS}:
        keyword.status = KeywordStatus.IN_PROGRESS
        keyword.status_changed_at = timezone.now()
        keyword_update_fields.extend(["status", "status_changed_at"])
    keyword.times_selected += 1
    keyword.last_selected_at = timezone.now()
    keyword_update_fields.extend(["times_selected", "last_selected_at"])
    if keyword_update_fields:
        keyword.save(update_fields=list(dict.fromkeys(keyword_update_fields)))
    return keyword


CONTENT_PACKAGE_STEP_KEYS = frozenset(
    {
        "build_content_package",
        "content_package",
        "package_article",
        "package_content_delivery",
        "package_delivery",
    }
)
CONTENT_PACKAGE_ARTIFACT_ALIASES = {
    "article_component_manifest": "article_component_manifest.json",
    "article_component_manifest_path": "article_component_manifest.json",
    "article_html": "article.html",
    "article_html_path": "article.html",
    "article_json": "article.json",
    "article_json_path": "article.json",
    "article_markdown": "article.md",
    "article_markdown_path": "article.md",
    "article_meta": "article_meta.json",
    "article_meta_path": "article_meta.json",
    "content_package": "delivery_package.json",
    "content_package_path": "delivery_package.json",
    "delivery_package": "delivery_package.json",
    "delivery_package_path": "delivery_package.json",
    "image_manifest": "image_manifest.json",
    "image_manifest_path": "image_manifest.json",
    "references": "references.json",
    "references_path": "references.json",
}
CONTENT_PACKAGE_ARTIFACT_NAMES = frozenset(
    {
        "article.html",
        "article.json",
        "article.md",
        "article.mdx",
        "article_component_manifest.json",
        "article_meta.json",
        "content_package.json",
        "delivery_package.json",
        "image_manifest.json",
        "references.json",
    }
)


def _recognized_content_package_artifact(key, value):
    if not isinstance(value, str) or not value.strip():
        return None
    key_text = str(key or "").strip()
    normalized_name = CONTENT_PACKAGE_ARTIFACT_ALIASES.get(key_text)
    if not normalized_name:
        normalized_name = key_text.rsplit("/", 1)[-1]
    if normalized_name not in CONTENT_PACKAGE_ARTIFACT_NAMES:
        return None
    return normalized_name, value.strip()


def _completed_content_package_artifacts_from_run(run):
    artifact_paths = {}
    for step in run.steps.all():
        if (
            step.step_key not in CONTENT_PACKAGE_STEP_KEYS
            or step.status != ContentFactoryStepStatus.COMPLETED
        ):
            continue
        artifacts = step.artifacts if isinstance(step.artifacts, list) else []
        for artifact in artifacts:
            if isinstance(artifact, str):
                recognized = _recognized_content_package_artifact(artifact.rsplit("/", 1)[-1], artifact)
            elif isinstance(artifact, dict):
                path = artifact.get("path") or artifact.get("url") or artifact.get("href")
                name = artifact.get("name") or artifact.get("filename") or artifact.get("key")
                recognized = _recognized_content_package_artifact(
                    name or str(path or "").rsplit("/", 1)[-1],
                    path,
                )
            else:
                recognized = None
            if recognized:
                name, path = recognized
                artifact_paths.setdefault(name, path)
    return artifact_paths


def _content_package_from_run(run):
    """The title, address and keyword of the article that a run packaged. None when it packaged none."""
    if not run:
        return None
    result = run.result or {}
    acceptance_summary = run.acceptance_summary or {}
    evidence_summary = acceptance_summary.get("evidence_summary") if isinstance(acceptance_summary.get("evidence_summary"), dict) else {}
    delivery_package = (
        result.get("delivery_package")
        or result.get("deliveryPackage")
        or result.get("content_package")
        or result.get("contentPackage")
        or {}
    )
    if not isinstance(delivery_package, dict):
        delivery_package = {}
    article_meta = result.get("article_meta") or result.get("articleMeta") or delivery_package.get("article_meta") or {}
    if not isinstance(article_meta, dict):
        article_meta = {}
    if not (
        acceptance_summary.get("content_packaged")
        or delivery_package
        or result.get("content_packaged")
        or evidence_summary.get("content_package_path")
        or _completed_content_package_artifacts_from_run(run)
    ):
        return None
    return {
        "title": (
            delivery_package.get("title")
            or article_meta.get("title")
            or evidence_summary.get("content_package_title")
            or result.get("title")
        ),
        "slug": delivery_package.get("slug") or article_meta.get("slug") or evidence_summary.get("content_package_slug") or result.get("slug"),
        "targetKeyword": (
            delivery_package.get("target_keyword")
            or delivery_package.get("targetKeyword")
            or article_meta.get("target_keyword")
            or article_meta.get("targetKeyword")
            or evidence_summary.get("content_package_target_keyword")
            or result.get("target_keyword")
            or result.get("targetKeyword")
        ),
    }


def _persist_article_memory_from_run(*, organization, run):
    if not run or run.workflow not in ARTICLE_WORKFLOWS:
        return None
    if run.status != ContentFactoryRunStatus.COMPLETED:
        return None
    content_package = _content_package_from_run(run)
    if not content_package:
        return None

    result = run.result or {}
    run_request = _run_mapping(run.run_request)
    title = str(content_package.get("title") or result.get("title") or "").strip()
    primary_keyword = str(
        content_package.get("targetKeyword")
        or result.get("target_keyword")
        or result.get("targetKeyword")
        or ""
    ).strip()
    if not title and primary_keyword:
        title = primary_keyword
    if not primary_keyword and title:
        primary_keyword = title
    if not title or not primary_keyword:
        return None

    slug = str(content_package.get("slug") or result.get("slug") or slugify(title) or run.run_id).strip()
    analytics_id = None
    raw_analytics_id = str(
        run_request.get("analytics_article_id")
        or run_request.get("analyticsArticleId")
        or result.get("analytics_article_id")
        or result.get("analyticsArticleId")
        or ""
    ).strip()
    if raw_analytics_id:
        try:
            analytics_id = uuid.UUID(raw_analytics_id)
        except (TypeError, ValueError, AttributeError):
            logger.warning("invalid_article_analytics_id run_id=%s value=%s", run.run_id, raw_analytics_id)
    from .article_editorial import upsert_written_article
    article, created = upsert_written_article(
        organization=organization, slug=slug, source_run_id=run.run_id,
        analytics_id=analytics_id,
        defaults={"title": title, "category": str(result.get("category") or "featured"),
                  "primary_keyword": primary_keyword, "published_at": timezone.now(),
                  "publish_status": ArticlePublishStatus.WRITTEN},
    )
    keyword, _keyword_created = ResearchedKeyword.objects.get_or_create(
        organization=organization,
        keyword_normalized=_normalize_keyword_memory(primary_keyword),
        defaults={"keyword": primary_keyword},
    )
    keyword.keyword = primary_keyword
    keyword.status = KeywordStatus.WRITTEN
    keyword.written_article = article
    keyword.status_changed_at = timezone.now()
    keyword.save(update_fields=["keyword", "status", "written_article", "status_changed_at"])
    return article


def _persist_completed_article_memory_if_possible(run):
    if not run or run.workflow not in ARTICLE_WORKFLOWS or run.status != ContentFactoryRunStatus.COMPLETED:
        return None
    domain = normalize_company_domain(run.domain)
    if not domain:
        return None
    organization = Organization.objects.filter(domain__iexact=domain).first()
    if organization is None:
        return None
    from founder_articles.runs import marked
    if not marked(run):
        return _persist_article_memory_from_run(organization=organization, run=run)
    try:
        with transaction.atomic():
            return _persist_article_memory_from_run(organization=organization, run=run)
    except Exception:
        # A finished article never waits for this table. Without a row it gets one when it is published.
        logger.exception("saved_article_memory_failed run=%s", run.run_id)
        return None


def _editorial_feedback_record_scope(record):
    """How far a learned rule reaches: `one_off` was about a single article, `durable_preference`
    rules feed every new one. A record that doesn't say counts as durable."""
    normalized = record.normalized_failure if isinstance(record.normalized_failure, dict) else {}
    distilled = normalized.get("distilled") if isinstance(normalized.get("distilled"), dict) else {}
    promoted = record.promoted_payload if isinstance(record.promoted_payload, dict) else {}
    hint = (
        promoted.get("article_component_feedback_hint")
        if isinstance(promoted.get("article_component_feedback_hint"), dict)
        else {}
    )
    scope = str(distilled.get("scope") or hint.get("scope") or promoted.get("scope") or "").strip().lower()
    if scope in {"one_off", "one-off", "oneoff"}:
        return "one_off"
    return "durable_preference"


def _article_keyword_from_run(run):
    run_request = _run_mapping(run.run_request)
    result = _run_mapping(run.result)
    package = _content_package_from_run(run) or {}
    return str(
        run_request.get("target_keyword")
        or run_request.get("targetKeyword")
        or result.get("target_keyword")
        or result.get("targetKeyword")
        or package.get("targetKeyword")
        or ""
    ).strip()


def _release_cancelled_article_keyword(organization, run):
    keyword_text = _article_keyword_from_run(run)
    keyword_key = _normalize_keyword_memory(keyword_text)
    if not keyword_key:
        return None
    keyword = ResearchedKeyword.objects.filter(
        organization=organization,
        keyword_normalized=keyword_key,
        status=KeywordStatus.IN_PROGRESS,
    ).first()
    if not keyword or keyword.written_article_id:
        return None
    keyword.status = KeywordStatus.PENDING
    keyword.status_changed_at = timezone.now()
    keyword.save(update_fields=["status", "status_changed_at"])
    return keyword


def _delete_written_article(article):
    """Delete a library row that never went live, and let its topic be picked again."""
    organization = article.organization
    # Reset keywords BEFORE the delete: written_article is SET_NULL, so
    # the FK lookup only works while the row still exists.
    ResearchedKeyword.objects.filter(
        organization=organization,
        written_article=article,
    ).update(
        status=KeywordStatus.PENDING,
        written_article=None,
        cooldown_until=None,
        status_changed_at=timezone.now(),
    )
    normalized_keyword = _normalize_keyword_memory(article.primary_keyword)
    if normalized_keyword and not (
        WrittenArticle.objects.filter(
            organization=organization,
            primary_keyword__iexact=article.primary_keyword,
        )
        .exclude(pk=article.pk)
        .exists()
    ):
        # Coverage memory also keys off bare WRITTEN keywords with no
        # FK; free those too unless another article still covers them.
        ResearchedKeyword.objects.filter(
            organization=organization,
            keyword_normalized=normalized_keyword,
            status=KeywordStatus.WRITTEN,
            written_article__isnull=True,
        ).update(
            status=KeywordStatus.PENDING,
            cooldown_until=None,
            status_changed_at=timezone.now(),
        )
    article.delete()


def forget_deleted_draft(organization, run):
    """Let the topic of a deleted draft be picked again, and keep earlier failed tries at it from taking its place.

    A topic that is live on the website stays covered.
    """
    from .article_publication_evidence import useful_delivery
    for attempt in _article_draft_group_members(run, organization):
        if attempt.pk != run.pk and attempt.status in FAILED_RUN_STATUSES and not useful_delivery(attempt):
            _hide_kept_draft_sibling(attempt, now=timezone.now())
    written = WrittenArticle.objects.filter(organization=organization, source_run_id=run.run_id).first()
    if written is not None:
        if written.publish_status != ArticlePublishStatus.WRITTEN:
            return
        _delete_written_article(written)
    # The writer may have given the article other search words than the topic it was asked for with.
    _release_cancelled_article_keyword(organization, run)


def _release_failed_article_keyword(organization, run):
    """Free an undelivered terminal topic without releasing another run's claim."""
    from founder_articles import unwritten
    from .article_publication_evidence import delivered_content

    def came_to_nothing(attempt):
        return unwritten.closed(attempt) or (attempt.status == ContentFactoryRunStatus.FAILED
                                             and not attempt.resume_available and not delivered_content(attempt))

    if (run.workflow not in ARTICLE_WORKFLOWS
            or run.domain != organization.domain
            or getattr(run, "organization_id", None) not in (None, organization.pk)
            or not came_to_nothing(run)):
        return None
    keyword_key = _normalize_keyword_memory(_article_keyword_from_run(run))
    if not keyword_key:
        return None
    with transaction.atomic():
        keyword = ResearchedKeyword.objects.select_for_update().filter(
            organization=organization, keyword_normalized=keyword_key,
            status=KeywordStatus.IN_PROGRESS,
        ).first()
        if not keyword or keyword.written_article_id:
            return None
        # A late failure/poll must not release a newer draft, a resumable run,
        # or saved delivery.
        siblings = ContentFactoryRun.objects.filter(
            domain=organization.domain, workflow__in=ARTICLE_WORKFLOWS, run_request__saved_article=True,
        ).exclude(pk=run.pk).exclude(
            status__in=[ContentFactoryRunStatus.CANCELLED, ContentFactoryRunStatus.DENIED],
        )
        for sibling in siblings:
            if getattr(sibling, "organization_id", None) not in (None, organization.pk):
                continue
            if _normalize_keyword_memory(_article_keyword_from_run(sibling)) != keyword_key:
                continue
            if not came_to_nothing(sibling):
                return None
        keyword.status = KeywordStatus.PENDING
        keyword.status_changed_at = timezone.now()
        keyword.save(update_fields=["status", "status_changed_at"])
        return keyword


def _article_cancel_receipt_conflict(run, remote_data):
    """Whether what the worker says about a stop can't be meant for this run."""
    from .article_publication_evidence import cancellation_receipt
    try:
        cancellation_receipt(run, remote_data)
    except (ValueError, TypeError):
        return True
    return False


def _cancel_local_article_run(*, run, organization, remote_data=None, cancellation_reason="unspecified",
                              cancelled_by="system"):
    """Cancel an article run locally and record why it stopped and who asked (IF-20).

    ``cancellation_reason``/``cancelled_by`` are allowlisted by run_cancellation;
    an unknown reason is recorded as ``unspecified``, which ops are alerted on.
    """
    cancellation_reason, cancelled_by = normalize_cancellation(cancellation_reason, cancelled_by)
    remote_data = remote_data if isinstance(remote_data, dict) else {}
    now = timezone.now()
    warnings = []
    if remote_data.get("error") and remote_data.get("retryable"):
        warnings.append(str(remote_data.get("error")))
    cleanup = remote_data.get("cleanup") if isinstance(remote_data.get("cleanup"), dict) else {}

    with transaction.atomic():
        locked_run = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        saved = _run_mapping(locked_run.result)
        if locked_run.status == ContentFactoryRunStatus.CANCELLED and saved.get("cancellation_reason"):
            # Already stopped with a recorded reason (say a lost worker): a later
            # owner delete or cancel of the same run never relabels that stop.
            cancellation_reason, cancelled_by = normalize_cancellation(
                saved.get("cancellation_reason"), saved.get("cancelled_by"))
        # Every caller is an owner action (cancel, delete-draft cascade, discard).
        # Settle a free first article from the pre-cancel state: consumed once
        # writing started on a live run, released by the bound no-effect stop
        # below otherwise, and held for the stop sweep when no stop came back.
        from .first_article_entitlement import settle_owner_cancel
        entitlement_hold = settle_owner_cancel(locked_run, remote_data)
        from .article_publication_evidence import cancellation_result
        from founder_articles import unwritten
        preserved = unwritten.stop_alone(locked_run, cancellation_result(locked_run, remote_data))
        if entitlement_hold == "stop_required" and "article_terminal_refund" not in preserved:
            # The sweep for stopped articles asks the worker for its stop, then releases.
            preserved = {**preserved, "reconciliation_refund_pending": True, "article_terminal_refund": {
                "status": "stop_required", "job_id": locked_run.run_id, "settlement_reason": "cancelled_without_stop"}}
        _release_cancelled_article_keyword(organization, locked_run)
        locked_run.steps.exclude(status=ContentFactoryStepStatus.COMPLETED).update(
            status=ContentFactoryStepStatus.CANCELLED,
            message=step_message(cancelled_by),
            error="",
        )
        locked_run.status = ContentFactoryRunStatus.CANCELLED
        locked_run.current_step = "cancelled"
        locked_run.approval_state = ContentFactoryApprovalState.NOT_REQUIRED
        locked_run.resume_available = False
        locked_run.error = ""
        locked_run.result = {
            **preserved,
            "status": ContentFactoryRunStatus.CANCELLED,
            "cancelled": True,
            "cancelled_at": now.isoformat(),
            "cancellation_reason": cancellation_reason,
            "cancelled_by": cancelled_by,
            "cleanup": cleanup,
            "warnings": warnings,
        }
        locked_run.save(
            update_fields=[
                "status",
                "current_step",
                "approval_state",
                "resume_available",
                "acceptance_summary",
                "verification_summary",
                "error",
                "result",
                "updated_at",
            ]
        )
        return locked_run


def _latest_baseline_snapshot(organization):
    return WebsiteBaselineSnapshot.objects.filter(organization=organization).order_by("-collected_at", "-created_at").first()


def _parse_baseline_collected_at(value):
    parsed = _parse_remote_datetime(value)
    return parsed or timezone.now()


def _baseline_payload_from_result(result):
    if not isinstance(result, dict):
        return {}
    baseline = result.get("baseline")
    return baseline if isinstance(baseline, dict) else {}


def _persist_baseline_snapshot_from_payload(*, organization, run=None, baseline=None, status_value="completed"):
    baseline = baseline if isinstance(baseline, dict) else _baseline_payload_from_result((run.result if run else {}) or {})
    if not baseline:
        return None
    collected_at = _parse_baseline_collected_at(baseline.get("collectedAt") or baseline.get("collected_at"))
    source_status = baseline.get("sourceStatus") or baseline.get("source_status") or {}
    metrics = baseline.get("metrics") if isinstance(baseline.get("metrics"), dict) else {}
    recommendations = baseline.get("recommendations") if isinstance(baseline.get("recommendations"), list) else []
    summary_text = baseline.get("summary") or ""
    summary = summary_text if isinstance(summary_text, dict) else {"text": str(summary_text or "")}
    raw_score = baseline.get("overallScore") if baseline.get("overallScore") is not None else baseline.get("overall_score")
    try:
        overall_score = int(raw_score) if raw_score is not None else None
    except (TypeError, ValueError):
        overall_score = None
    # A provider response cannot claim a different project or revision.
    # Only a matching local dispatch can supply this evidence.
    baseline = dict(baseline)
    baseline.pop("startup_website_scope", None)
    if (run and run.organization_id == organization.pk and run.workflow == "website_baseline"
            and (scope := _run_mapping(run.run_request).get("startup_website_scope"))):
        baseline["startup_website_scope"] = scope
    snapshot, _created = WebsiteBaselineSnapshot.objects.update_or_create(
        organization=organization,
        run_id=str((run.run_id if run else baseline.get("runId") or baseline.get("run_id")) or ""),
        defaults={
            "domain": normalize_company_domain(baseline.get("domain") or organization.domain),
            "status": status_value,
            "collected_at": collected_at,
            "overall_score": overall_score,
            "summary": summary,
            "metrics": metrics,
            "source_status": source_status if isinstance(source_status, dict) else {},
            "recommendations": recommendations,
            "raw_payload": baseline,
        },
    )
    return snapshot


def _baseline_is_fresh(snapshot) -> bool:
    if not snapshot:
        return False
    return snapshot.collected_at >= timezone.now() - timedelta(days=BASELINE_FRESH_DAYS)


def _baseline_requirement_satisfied(config, snapshot) -> bool:
    return bool(config.baseline_skipped_at or _baseline_is_fresh(snapshot))


# Mirror of calculate_overall_score in content-factory backend/website_baseline.py.
# The producer computes the score at collection time; Django must recompute it when
# the Google traffic merge changes a metric after the fact, so keep the two in sync.
BASELINE_SCORE_WEIGHTS = {
    "technicalHealth": 40,
    "lighthouse": 25,
    "authority": 10,
    "organicSearch": 10,
    "aiVisibility": 10,
    "traffic": 5,
}


def _calculate_baseline_overall(metrics):
    metrics = baseline_display_metrics(metrics)
    weighted_total = 0.0
    used_weight = 0
    for key, weight in BASELINE_SCORE_WEIGHTS.items():
        metric = (metrics or {}).get(key)
        if not isinstance(metric, dict) or metric.get("status") != "measured":
            continue
        try:
            score = float(metric.get("score"))
        except (TypeError, ValueError):
            continue
        weighted_total += score * weight
        used_weight += weight
    if used_weight <= 0:
        return {"score": None, "coverage": 0}
    total_weight = sum(BASELINE_SCORE_WEIGHTS.values())
    return {
        "score": math.floor(min(100.0, max(0.0, weighted_total / used_weight)) + 0.5),
        "coverage": int(round(min(100.0, max(0.0, used_weight / total_weight * 100)))),
    }


def _baseline_summary_payload(score, source_status):
    # Bands match the frontend scorecard legend (80+/50+) and the producer's
    # summary text in content-factory backend/tasks.py.
    if score is None:
        text = "Website baseline could not compute a score yet."
    elif score >= 80:
        text = "Website baseline is strong."
    elif score >= 50:
        text = "Website baseline is fair — on the right track with room to grow."
    else:
        text = "Website baseline needs work."
    missing = [key for key in BASELINE_SCORE_WEIGHTS if (source_status or {}).get(key) != "measured"]
    if score is not None and missing:
        text = f"{text} {len(missing)} data source(s) still need connection or configuration."
    return {"text": text}


def _serialize_baseline_history_point(snapshot):
    metrics = baseline_display_metrics(snapshot.metrics)
    metric_scores = {}
    metric_methods = {}
    for key, metric in metrics.items():
        score = None
        if isinstance(metric, dict) and metric.get("status") == "measured":
            raw_score = metric.get("score")
            if isinstance(raw_score, (int, float)):
                score = float(raw_score)
        metric_scores[key] = score
        if isinstance(metric, dict):
            metric_methods[key] = metric.get("methodVersion")
    overall = _calculate_baseline_overall(metrics)
    return {
        "id": snapshot.id,
        "runId": snapshot.run_id,
        "status": snapshot.status,
        "collectedAt": snapshot.collected_at.isoformat(),
        "overallScore": overall["score"],
        "scoreCoverage": overall["coverage"],
        "metricScores": metric_scores,
        "metricMethods": metric_methods,
        "metricContexts": {
            key: {field: metric.get(field) for field in ("promptSetId", "countryCode", "providerCount", "requestedProviderCount") if field in metric}
            for key, metric in metrics.items() if isinstance(metric, dict) and key == "aiVisibility"
        },
    }


# Metric payload fields the baseline cards render in compact (summary) views. Keep
# in sync with mlai-au VibeMarketingStartupBaselineSetup (BaselineMetricCard,
# MetricVisual, findAiPlatformPayload).
_COMPACT_BASELINE_METRIC_FIELDS = {
    "status",
    "score",
    "message",
    "verified",
    "reasonCode",
    "retryAfterSeconds",
    "metricLabel",
    "source",
    "methodVersion",
    "domainRating",
    "measurementDate",
    "responseCount",
    "mentionCount",
    "citationCount",
    "requestedCount",
    "queryCount",
    "providerCount",
    "requestedProviderCount",
    "countryCode",
    "requestedCountryCode",
    "measurementType",
    "evidenceVersion",
    "locationTargeting",
    "promptSetId",
    "authorityScore",
    "backlinks",
    "referringDomains",
    "last28Days",
    "last90Days",
    "googleSearchConsole",
    "googleAnalytics",
    "displayRows",
    "providers",
    "articleCitations",
    "citedPages",
    "aiQuotes",
}


def _compact_baseline_metric(metric):
    if not isinstance(metric, dict):
        return metric
    compacted = {key: value for key, value in metric.items() if key in _COMPACT_BASELINE_METRIC_FIELDS}
    if "providers" in compacted:
        compacted["providers"] = compact_ai_providers(compacted["providers"])
        for field in ("countryCode", "requestedCountryCode", "measurementType", "evidenceVersion", "locationTargeting"):
            compacted.pop(field, None)
        compacted.update(ai_answer_metadata(metric))
    return compacted


def _serialize_baseline_snapshot(snapshot, config=None, *, compact=False):
    if not snapshot:
        return {
            "status": "missing",
            "passed": bool(config and config.baseline_skipped_at),
            "skipped": bool(config and config.baseline_skipped_at),
            "skippedAt": config.baseline_skipped_at.isoformat() if config and config.baseline_skipped_at else None,
            "skipReason": config.baseline_skip_reason if config else "",
        }
    metrics = baseline_display_metrics(snapshot.metrics)
    source_status = {**(snapshot.source_status or {}), **{
        key: value.get("status") for key, value in metrics.items() if isinstance(value, dict)
    }}
    overall = _calculate_baseline_overall(metrics)
    recommendations = snapshot.recommendations
    if compact:
        metrics = {
            key: _compact_baseline_metric(value)
            for key, value in metrics.items()
        }
        recommendations = list(snapshot.recommendations or [])[:3]
    return {
        "id": snapshot.id,
        "runId": snapshot.run_id,
        "domain": snapshot.domain,
        "status": snapshot.status,
        "passed": _baseline_requirement_satisfied(config, snapshot) if config else _baseline_is_fresh(snapshot),
        "stale": not _baseline_is_fresh(snapshot),
        "collectedAt": snapshot.collected_at.isoformat(),
        "overallScore": overall["score"],
        "scoreCoverage": overall["coverage"],
        "summary": _baseline_summary_payload(overall["score"], source_status),
        "metrics": metrics,
        "sourceStatus": source_status,
        "recommendations": recommendations,
        "skipped": bool(config and config.baseline_skipped_at),
        "skippedAt": config.baseline_skipped_at.isoformat() if config and config.baseline_skipped_at else None,
        "skipReason": config.baseline_skip_reason if config else "",
    }


def _merge_google_metrics_into_baseline(snapshot, google_metrics):
    if not snapshot:
        return None
    payload = dict(snapshot.raw_payload or {})
    metrics = baseline_display_metrics(payload.get("metrics") or snapshot.metrics or {})
    source_status = dict(payload.get("sourceStatus") or snapshot.source_status or {})
    source_status.update({key: metric.get("status") for key, metric in metrics.items() if isinstance(metric, dict)})
    traffic = (google_metrics or {}).get("traffic") or {}
    metrics["traffic"] = traffic
    source_status["traffic"] = traffic.get("status", "unavailable")
    for key, value in ((google_metrics or {}).get("sourceStatus") or {}).items():
        source_status[key] = value
    payload["metrics"] = metrics
    payload["sourceStatus"] = source_status
    payload["googleEnrichedAt"] = timezone.now().isoformat()
    # The merge changes the traffic metric, so the collection-time score and
    # summary are stale — recompute them with the producer's weights.
    overall = _calculate_baseline_overall(metrics)
    snapshot.overall_score = overall["score"]
    payload["overallScore"] = overall["score"]
    payload["scoreCoverage"] = overall["coverage"]
    summary = _baseline_summary_payload(
        overall["score"],
        source_status,
    )
    snapshot.summary = summary
    payload["summary"] = summary["text"]
    snapshot.metrics = metrics
    snapshot.source_status = source_status
    snapshot.raw_payload = payload
    snapshot.save(update_fields=["overall_score", "summary", "metrics", "source_status", "raw_payload", "updated_at"])
    return snapshot


def _google_baseline_connect_url(request, context=None):
    if request is None:
        return ""
    for setting_name in ("FOUNDER_TOOLS_URL", "VIBE_RAISING_URL", "DEFAULT_FRONTEND_URL"):
        value = str(getattr(settings, setting_name, "") or "").strip()
        if value:
            frontend_base_url = value.rstrip("/")
            break
    else:
        frontend_base_url = "http://localhost:5173" if getattr(settings, "DEBUG", False) else "https://mlai.au"
    # Pin the connect to the company being viewed: google_connect binds the
    # GoogleConnection to ?company_id, and the return URL must reopen the same
    # company's baseline page — otherwise a multi-startup founder connects the
    # wrong startup and the card stays "Needs connection" forever.
    company_id = ""
    if context is not None and getattr(context, "company", None) is not None:
        company_id = str(context.company.id)
    next_path = "/founder-tools/marketing/create?step=baseline&googleBaseline=refresh"
    if company_id:
        next_path = f"{next_path}&company_id={company_id}"
    next_url = f"{frontend_base_url}{next_path}"
    query = {"scope": "website_baseline", "next": next_url}
    if company_id:
        query["company_id"] = company_id
    user = getattr(request, "user", None)
    if getattr(user, "is_authenticated", False):
        from integrations.views import mint_google_connect_ticket

        query["ticket"] = mint_google_connect_ticket(user)
    return request.build_absolute_uri(f"/integrations/connect/google?{urlencode(query)}")


def _serialize_startup_profile(organization):
    from founder_tools.profile_fields import profile_details

    extra = profile_details(organization)
    try:
        profile = organization.startup_profile
    except Exception:
        return {
            **extra,
            "shortDescription": "",
            "problemSolved": "",
            "targetAudience": "",
            "readers": "",
            "founderNames": [],
            "stage": "",
            "organizationKind": "",
            "notes": "",
            "companyAliases": [],
            "domainAliases": [],
        }
    return {
        **extra,
        "shortDescription": profile.short_description,
        "problemSolved": profile.problem_solved,
        "targetAudience": people(profile.target_audience),
        "readers": startup_words.readers(profile.target_audience),      # The same, as words for a sentence.
        "founderNames": list(profile.founder_names or []),
        "stage": profile.stage,
        "organizationKind": getattr(profile, "organization_kind", ""),
        "notes": profile.notes,
        "companyAliases": list(profile.company_aliases or []),
        "domainAliases": [d for d in profile.domain_aliases or []
                          if not str(d).lower().rstrip(".").endswith(".invalid")],
        "competitorDomains": list(profile.competitor_domains or []),
        "positiveKeywords": list(profile.positive_keywords or []),
    }


def _autofill_startup_profile_payload(organization):
    try:
        profile = organization.startup_profile
    except Exception:
        return {
            "short_description": "",
            "problem_solved": "",
            "target_audience": "",
            "founder_names": [],
            "stage": "",
            "organization_kind": "",
            "notes": "",
        }
    return {
        "short_description": profile.short_description,
        "problem_solved": profile.problem_solved,
        "target_audience": people(profile.target_audience),
        "founder_names": list(profile.founder_names or []),
        "stage": profile.stage,
        "organization_kind": getattr(profile, "organization_kind", ""),
        "notes": profile.notes,
    }


def _autofill_profile_fields_payload(startup_profile):
    return {
        "shortDescription": str(startup_profile.get("short_description") or ""),
        "problemSolved": str(startup_profile.get("problem_solved") or ""),
        "targetAudience": str(startup_profile.get("target_audience") or ""),
        "location": "",
        "founderNames": list(startup_profile.get("founder_names") or []),
        "stage": str(startup_profile.get("stage") or ""),
        "organizationKind": str(startup_profile.get("organization_kind") or ""),
        "abn": "",
    }


def _autofill_draft_existing_fields(saved_fields, data, *, drop_invalid=False):
    """Forward whitelisted local form values without writing saved profiles.

    Explicit empty strings/lists describe the local draft, not a request to
    clear saved data. Top-level answers take precedence over nested context.
    Author and audience fields remain the saved values managed elsewhere.
    With ``drop_invalid`` (the P1.5 one-field start) a LinkedIn URL that
    cannot be normalised keeps the saved value instead of raising.
    """
    containers = [
        value for key in ("existing_fields", "existingFields")
        if isinstance(value := data.get(key), dict)
    ]
    context_sources = [*containers, data]
    profile_sources = []
    for container in [*containers, data]:
        profile_sources.append(container)
        profile_sources.extend(
            value for key in ("profile_fields", "profileFields")
            if isinstance(value := container.get(key), dict)
        )
    profile_sources.append(data)

    def submitted(sources, aliases, *, is_list=False, revenue=False):
        for source in reversed(sources):
            for alias in aliases:
                if alias not in source:
                    continue
                value = source[alias]
                if is_list:
                    if isinstance(value, str):
                        return True, string_list_from_value(value)
                    if isinstance(value, list) and all(isinstance(item, str) for item in value):
                        return True, [item.strip() for item in value if item.strip()]
                elif revenue and isinstance(value, bool):
                    return True, "yes" if value else "no"
                elif isinstance(value, str):
                    return True, value.strip()
        return False, None

    draft = dict(saved_fields)
    for key, aliases in {
        "brandName": ("brandName", "brand_name"),
        "companyContext": ("companyContext", "company_context"),
        "companyLinkedInUrl": ("companyLinkedInUrl", "company_linkedin_url"),
        "competitors": ("competitors", "competitorDomains", "competitor_domains"),
        "seedKeywords": ("seedKeywords", "seed_keywords", "positiveKeywords", "positive_keywords"),
    }.items():
        provided, value = submitted(
            context_sources, aliases, is_list=key in {"competitors", "seedKeywords"}
        )
        if provided:
            if key == "companyLinkedInUrl":
                try:
                    value = normalize_company_linkedin_url(value)
                except ValueError:
                    if not drop_invalid:
                        raise
                    continue
            draft[key] = value

    profile_fields = dict(saved_fields.get("profileFields") or {})
    for key, aliases in {
        "shortDescription": ("shortDescription", "short_description"),
        "problemSolved": ("problemSolved", "problem_solved"),
        "stage": ("stage",),
        "organizationKind": ("organizationKind", "organization_kind"),
        "hasRevenue": ("hasRevenue", "has_revenue"),
        "notes": ("notes",),
        "abn": ("abn",),
        "acn": ("acn",),
    }.items():
        provided, value = submitted(profile_sources, aliases, revenue=key == "hasRevenue")
        if provided:
            profile_fields[key] = value
    draft["profileFields"] = profile_fields
    return draft


def _run_mapping(value):
    return value if isinstance(value, dict) else {}


# What this server itself writes into a run's result. The worker doesn't send these back, so a look at the worker must
# not erase them.
DJANGO_OWNED_ARTICLE_RESULT_KEYS = (
    "article_admission_notice",
    "island_research_refunded",
    "island_research_selection",
    "refunded_points",
    "ops_alerts",
    "cancellation_reason",
    "cancelled_by",
    # run_cancellation.DRAFT_DELETED_AT_KEY. A literal, as in service_views, so
    # the AST-extracted merge tests can exec this tuple on its own.
    "draft_deleted_at",
)
# Written by the backend itself (ops alert receipts, owner cancellation reason).
# A saved non-empty value always wins over a worker snapshot or status poll.
DJANGO_AUTHORITATIVE_ARTICLE_RESULT_KEYS = frozenset({"ops_alerts", "cancellation_reason", "cancelled_by"})


def _merge_django_owned_article_result(local_result, remote_result):
    from content_factory.article_publication_evidence import SETTLEMENT_RESULT_KEYS
    from .p2_foundation import P2_BACKEND_RESULT_KEYS
    local = _run_mapping(local_result)
    # A status poll of a failed run must not erase, or invent, its refund work.
    backend_keys = SETTLEMENT_RESULT_KEYS | P2_BACKEND_RESULT_KEYS | {"research_delivery_v1", "reviewed_settlement_v1"}
    merged = {key: value for key, value in _run_mapping(remote_result).items() if key not in backend_keys or key in local}
    for key, value in local.items():
        if key in backend_keys:
            merged[key] = value
        elif (key in DJANGO_OWNED_ARTICLE_RESULT_KEYS and value not in (None, "", {}, [])
                and (key in DJANGO_AUTHORITATIVE_ARTICLE_RESULT_KEYS or merged.get(key) in (None, "", {}, []))):
            merged[key] = value
    return merged


def _run_source_run_id(run):
    run_request = _run_mapping(run.run_request)
    result = _run_mapping(run.result)
    return str(
        run_request.get("source_run_id")
        or run_request.get("sourceRunId")
        or result.get("source_run_id")
        or result.get("sourceRunId")
        or ""
    ).strip()


def _resolve_article_root_run_id(run_id, source_map, *, visited=None):
    """Follow a run's sources to its root run id.

    ``source_map`` maps ``run_id -> source_run_id`` (the immediate parent).
    Returns the deepest reachable ancestor, so an article and every try that
    came from it resolve to one stable key.

    - Empty/missing source -> the run is its own root.
    - Source present but absent from ``source_map`` (ancestor outside the scan
      window) -> that source id is used as the root key.
    - ``visited`` guards against cycles so a malformed chain cannot infinite-loop.
    """
    visited = visited if visited is not None else set()
    current = run_id
    while True:
        if current in visited:
            return current
        visited.add(current)
        source = source_map.get(current, "")
        if not source:
            return current
        if source not in source_map:
            return source
        current = source


def _article_draft_keyword_by_root(runs, source_map):
    """Map each lineage root -> its normalized keyword (newest non-empty wins).

    Lets a run without a keyword of its own inherit the topic keyword of its root,
    so it groups with the article rather than splitting into its own card.
    Callers pass ``runs`` newest-first so the most recent keyword wins per root.
    """
    keyword_by_root = {}
    for run in runs:
        _, keyword = _article_draft_title_keyword(run)
        normalized = _normalize_keyword_memory(keyword)
        if not normalized:
            continue
        root = _resolve_article_root_run_id(run.run_id, source_map)
        keyword_by_root.setdefault(root, normalized)
    return keyword_by_root


def _article_draft_job_key(run, source_map, keyword_by_root):
    """Use article/lineage identity for targeted work; retain legacy topic grouping."""
    request = _run_mapping(run.run_request)
    brief = request.get("editorial_brief") or request.get("editorialBrief")
    if isinstance(brief, dict):
        analytics_id = request.get("analytics_article_id") or request.get("analyticsArticleId")
        if analytics_id:
            return "article:" + str(analytics_id)
        return "editorial-root:" + _resolve_article_root_run_id(run.run_id, source_map)

    root = _resolve_article_root_run_id(run.run_id, source_map)
    _, keyword = _article_draft_title_keyword(run)
    normalized = _normalize_keyword_memory(keyword) or keyword_by_root.get(root, "")
    if normalized:
        return f"kw:{normalized}"
    return f"root:{root}"


def _article_draft_group_members(run, organization):
    """Return every non-cancelled article run belonging to ``run``'s topic job.

    The dashboard draft list collapses every attempt at a topic into one card
    keyed by the topic job key. Deleting that card must cancel the whole job;
    otherwise cancelling only the representative run just promotes another attempt
    back into the card. A kept article (founder_articles) is not an attempt: it is
    deleted on its own, by the founder who opened it.
    """
    members = list(
        ContentFactoryRun.objects.filter(
            domain=organization.domain,
            workflow__in=ARTICLE_WORKFLOWS,
            run_request__saved_article=True,
            founder_article__isnull=True,
        ).exclude(status=ContentFactoryRunStatus.CANCELLED).order_by("-updated_at")
    )
    source_map = {member.run_id: _run_source_run_id(member) for member in members}
    # The clicked run may not be in the fetched set; make sure it is resolvable.
    if run.run_id not in source_map:
        source_map[run.run_id] = _run_source_run_id(run)
    scope = members if any(member.pk == run.pk for member in members) else members + [run]
    keyword_by_root = _article_draft_keyword_by_root(scope, source_map)
    target_key = _article_draft_job_key(run, source_map, keyword_by_root)
    group = [
        member
        for member in members
        if _article_draft_job_key(member, source_map, keyword_by_root) == target_key
    ]
    if all(member.pk != run.pk for member in group):
        group.append(run)
    return group


def _hide_kept_draft_sibling(sibling, *, now):
    """Hide a finished sibling a draft delete kept, without changing its outcome.

    Its status, error and billing state stay as they are. It is hidden wherever
    a cancelled run is (the drafts list, latest runs, publish evidence), so the
    deleted card does not come back as an older attempt. ``updated_at`` is left
    alone so refund and alert sweeps keyed on it see the run exactly as before.
    Returns False when the run is no longer finished (the worker revived it).
    """
    with transaction.atomic():
        locked = ContentFactoryRun.objects.select_for_update().filter(pk=sibling.pk).first()
        if locked is None or locked.status not in DRAFT_DELETE_KEEPS_STATUSES:
            return False
        result = dict(_run_mapping(locked.result))
        if not result.get(DRAFT_DELETED_AT_KEY):
            result[DRAFT_DELETED_AT_KEY] = now.isoformat()
            ContentFactoryRun.objects.filter(pk=locked.pk).update(result=sanitize_json_for_postgres(result))
        return True


COMPACT_RUN_RESULT_KEYS = {
    "article_admission_notice",
    "blocking_code",
    "blockingCode",
    "blocking_reason",
    "blockingReason",
    "delivery_mode",
    "deliveryMode",
    "next_action",
    "nextAction",
    "recovery",
    "requires_user_action",
    "requiresUserAction",
    "resolved_delivery_mode",
    "retry_available",
    "retryAvailable",
    "stale",
    "stale_reason",
}

COMPACT_DISCOVERY_RESULT_KEYS = {
    "candidates",
    "keyword_options",
    "keywords",
    "options",
    "selected",
    "selection",
    "selection_data",
    "topic_candidates",
    "topic_options",
    "topics",
}

COMPACT_AUTOFILL_RESULT_KEYS = {
    "researchReview",
    "adjacentOrganizations",
    "brandName",
    "companyContext",
    "companyLinkedInUrl",
    "competitorGroups",
    "competitorCount",
    "competitorSuggestions",
    "competitors",
    "directCompetitors",
    "keywordCandidateCount",
    "linkedinProfile",
    "partial",
    "profileFields",
    "editorialSuggestions",
    "researchDepth",
    "researchQuality",
    "researchSummary",
    "seedKeywords",
    "seedKeywordCount",
    "seoCompetitors",
    "sourceCount",
    "sources",
    "warnings",
}

COMPACT_AUTOFILL_LIST_LIMITS = {
    "adjacentOrganizations": 12,
    "competitorSuggestions": 12,
    "competitors": 12,
    "directCompetitors": 12,
    "seedKeywords": 24,
    "seoCompetitors": 12,
    "sources": 12,
    "warnings": 12,
}


def _compact_result_value(key, value):
    if isinstance(value, list):
        return value[: COMPACT_AUTOFILL_LIST_LIMITS.get(key, 12)]
    return value


def _source_looks_like_autofill_payload(source):
    if not isinstance(source, dict):
        return False
    return any(
        source.get(key) not in (None, "", [], {})
        for key in (
            "profileFields",
            "companyContext",
            "companyLinkedInUrl",
            "directCompetitors",
            "competitors",
            "seedKeywords",
            "researchReview",
            "researchQuality",
        )
    )


def _compact_autofill_payload_from_sources(sources):
    compact = {}
    autofill_sources = []
    for source in sources:
        nested = _run_mapping(source.get("autofill"))
        if nested:
            autofill_sources.append(nested)
        if _source_looks_like_autofill_payload(source):
            autofill_sources.append(source)

    for source in autofill_sources:
        for key in COMPACT_AUTOFILL_RESULT_KEYS:
            value = source.get(key)
            if value not in (None, "", [], {}):
                compact.setdefault(key, _compact_result_value(key, value))
    return compact


def _compact_result_for_run(run):
    result = _run_mapping(run.result)
    if result.get("island_research"):
        return {
            "adopted_proposal_ids": result.get("island_research_selection", {}).get("selected_ids", []),
            **{key: result.get(key) for key in ("island_research", "message", "keyword_count", "market", "source", "researched_at", "island_research_refunded", "refunded_points")},
            "suggested_islands": [
                {key: item.get(key) for key in ("id", "name", "description", "pillar_keyword", "metrics", "keywords")}
                for item in result.get("suggested_islands", []) if isinstance(item, dict)
            ],
        }
    compact = {}
    sources = [result, _run_mapping(result.get("result")), _run_mapping(result.get("latest_control_response"))]
    keys = set(COMPACT_RUN_RESULT_KEYS)
    if run.workflow in DISCOVERY_WORKFLOWS:
        keys.update(COMPACT_DISCOVERY_RESULT_KEYS)
    if run.workflow == "startup_autofill":
        keys.update(COMPACT_AUTOFILL_RESULT_KEYS)
    for source in sources:
        for key in keys:
            value = source.get(key)
            if value not in (None, "", [], {}):
                compact.setdefault(key, _compact_result_value(key, value))
    if run.workflow == "startup_autofill":
        autofill = _compact_autofill_payload_from_sources(sources)
        if autofill:
            compact["autofill"] = autofill
            if autofill.get("warnings") and not compact.get("warnings"):
                compact["warnings"] = autofill["warnings"]
    return compact


def _serialize_run_steps(run, *, compact=False):
    step_states = []
    for step in run.steps.order_by("display_order", "id"):
        step_states.append(
            {
                "key": step.step_key,
                "name": step.step_key.replace("_", " ").title(),
                "required": step.required,
                "status": step.status,
                "attempts": step.attempts,
                "message": step.message or "",
                "error": step.error or "",
                "artifacts": [] if compact else step.artifacts or [],
                "startedAt": step.started_at.isoformat() if step.started_at else None,
                "completedAt": step.completed_at.isoformat() if step.completed_at else None,
            }
        )
    return step_states


def _run_blocking_detail(result):
    root = _run_mapping(result)
    sources = [
        root,
        _run_mapping(root.get("result")),
        _run_mapping(root.get("latest_control_response")),
        _run_mapping(root.get("latestControlResponse")),
        _run_mapping(root.get("diagnostics")),
        _run_mapping(root.get("content_factory_response")),
        _run_mapping(root.get("contentFactoryResponse")),
    ]

    def first_value(*keys):
        for source in sources:
            for key in keys:
                value = source.get(key)
                if value in (None, "", [], {}):
                    continue
                text = str(value).strip()
                if text:
                    return text
        return ""

    return {
        "reason": first_value("blocking_reason", "blockingReason"),
        "code": first_value("blocking_code", "blockingCode"),
    }


_RESEARCH_SHORTFALL_ERROR_CODES = {"INSUFFICIENT_SOURCE_SUPPORT"}


def _humanized_run_failure_message(run, result):
    """A stable, user-facing failure message for a deterministic research shortfall.

    content-factory's humanized text rides the generation_failed callback into
    run.error, but a later status poll can overwrite run.error with the raw internal
    phrasing (e.g. "Collected only 3 usable research sources ..."). Rendering the
    message here keeps the wizard copy stable and honest regardless of which sync path
    last wrote run.error.

    Gated on ``not run.resume_available``: the INSUFFICIENT_SOURCE_SUPPORT code is
    shared by resumable failures (transient scrape storms, ground_section
    evidence-starved) for which "too narrow — try a broader topic" would be wrong.
    content-factory sends resume_available=False only for the deterministic
    sparse-corpus case, and run.resume_available is durable on the run (unlike
    diagnostics, which a poll may drop), so it is the reliable signal here. Returns
    None otherwise (the caller falls back to the raw error text).
    """
    error_code = str(result.get("error_code") or "").strip().upper()
    if error_code not in _RESEARCH_SHORTFALL_ERROR_CODES or run.resume_available:
        return None
    diagnostics = _run_mapping(result.get("diagnostics"))
    usable = diagnostics.get("usable_source_count")
    minimum = diagnostics.get("minimum_usable_sources")
    if isinstance(usable, int) and isinstance(minimum, int):
        detail = (
            f"we found only {usable} of the {minimum} quality source pages needed "
            "to write a well-grounded article"
        )
    else:
        detail = "we could not find enough quality source pages to write a well-grounded article"
    return (
        f"This topic looks too narrow to research well — {detail}. "
        "Try a broader or more common topic."
    )


# The worker's own copies of an article. They are large, and the article has a page of its own.
ARTICLE_COPY_RESULT_KEYS = frozenset({
    "review_draft_html", "reviewDraftHtml", "component_manifest", "componentManifest", "delivery_package",
    "deliveryPackage", "content_package", "contentPackage", "section_issues", "sectionIssues",
})
# Our own notes about who had started a run. Nothing writes them any more; older rows still hold them.
OLDER_NOTES_PREFIX = "run_owner_"


def _result_without_article_copies(result):
    return {
        key: _result_without_article_copies(value)
        if key in {"result", "latest_control_response"} and isinstance(value, dict) else value
        for key, value in result.items()
        if key not in ARTICLE_COPY_RESULT_KEYS and not str(key).startswith(OLDER_NOTES_PREFIX)
    }


def _run_copy_id(run, organization):
    """Which of the apps' own lines fits a run (still working, an ask, stopped), or None for none of them."""
    from .founder_journey import is_owner_initiated_stop
    from .registry_policy import copy_id_for
    result = _run_mapping(run.result)
    copy_id = copy_id_for(
        result.get("error_code"), organization=organization,
        terminal=run.status in {"failed", "blocked", "cancelled", "denied"}, self_heal=_run_mapping(result.get("self_heal_v1")),
    )
    # Their own choice. The apps say so, and nothing is broken.
    return None if copy_id in {"fixing", "stopped"} and is_owner_initiated_stop(run) else copy_id


def _nested_run_result_value(result, *keys):
    """First nonempty value from a run result and its common worker wrappers."""
    for source in (
        result,
        _run_mapping(result.get("result")),
        _run_mapping(result.get("latest_control_response")),
    ):
        for key in keys:
            value = source.get(key)
            if value not in (None, "", [], {}):
                return value
    return None


def _serialize_run(run, *, context=None, mode="full"):
    from content_factory.billing import public_run_billing_receipt
    from content_factory.run_queue_position import queue_position_payload
    from content_factory.run_state import reliability_presentation
    from .first_article_entitlement import entitlement_payload
    from .island_research import topic_research_by_founder
    from .startup_first_profile import is_first_topics
    compact = mode in {"summary", "status"}
    request = _run_mapping(run.run_request)
    result = _run_mapping(run.result)
    delivery_mode = str(request.get("delivery_mode") or request.get("deliveryMode") or "")
    confirmed = request.get("delivery_mode_confirmed", request.get("deliveryModeConfirmed",
        request.get("delivery_mode_explicit", request.get("deliveryModeExplicit"))))
    copy_id = _run_copy_id(run, getattr(context, "organization", None) or run.organization)
    billing_receipt = public_run_billing_receipt(request, result)
    if topic_research_by_founder(run) and not is_first_topics(run):
        # The apps say that a founder's own research failed, never that an automation's or our own first one did.
        billing_receipt["startedByFounder"] = True
    saved_brief = request.get("editorial_brief") or request.get("editorialBrief")
    editorial_snapshot = ({"schema_version": 1, "writing_run_id": run.run_id,
        "recorded_at": run.created_at.isoformat(), "brief": saved_brief,
        "admission": request.get("editorial_admission"),
        "provenance_status": "recorded" if request.get("editorial_admission") else "partial"} if saved_brief else None)
    blocking_detail = _run_blocking_detail(result)
    humanized_failure_message = _humanized_run_failure_message(run, result)
    content_island = _run_content_island_payload(run)
    return public_run_payload({
        "runId": run.run_id,
        **({"copyId": copy_id} if copy_id else {}),
        **billing_receipt,
        "editorialSnapshot": editorial_snapshot,
        "workflow": run.workflow,
        "domain": run.domain,
        "deliveryMode": delivery_mode,
        "deliveryModeConfirmed": bool(delivery_mode) and (confirmed is True or str(confirmed).lower() in {"true", "1"}),
        "status": run.status,
        "currentStep": run.current_step,
        "sourceRunId": _run_source_run_id(run) or None,
        "resumeAvailable": run.resume_available,
        "createdAt": run.created_at.isoformat(),
        "updatedAt": run.updated_at.isoformat(),
        "stepOrder": run.step_order or [],
        "steps": _serialize_run_steps(run, compact=compact),
        "warnings": result.get("warnings") or run.acceptance_summary.get("warnings") or [],
        "errors": [humanized_failure_message] if humanized_failure_message
                  else [run.error] if run.error else result.get("errors") or [],
        "errorCode": result.get("error_code"),
        "blockingReason": blocking_detail["reason"] or None,
        "blockingCode": blocking_detail["code"] or None,
        "artifacts": [] if compact else _nested_run_result_value(result, "artifacts") or [],
        "diagnostics": {} if compact else (
            result.get("diagnostics") or run.verification_summary or _nested_run_result_value(result, "diagnostics") or {}),
        "stale": bool(result.get("stale")),
        "staleReason": result.get("stale_reason"),
        "retryAvailable": bool(result.get("retry_available") or run.resume_available),
        "resumeGeneration": result.get("resume_generation"),
        "isCurrentAttempt": result.get("is_current_attempt"),
        "failureStep": result.get("failure_step"),
        "queueName": result.get("queue_name"),
        "queuedAt": result.get("queued_at"),
        **queue_position_payload(run),
        **({"contentIsland": content_island, "content_island": content_island} if content_island else {}),
        "result": _compact_result_for_run(run) if compact else _result_without_article_copies(result),
        **reliability_presentation(result, status=run.status, workflow=run.workflow,
                                   current_step=run.current_step, resume_available=run.resume_available,
                                   approval_state=run.approval_state),
        **entitlement_payload(run),
        **cancellation_payload(run.result),
    })


DAILY_RESEARCH_NEEDS = {
    "website_required": "Add your startup's website to turn on daily research.",
    "delivery_channel_required": "Connect email, Slack or WhatsApp under Content notifications to turn on daily research.",
}


def _daily_research_check(organization, config):
    """Whether daily research can be on, and what is missing: a website to research for, and somewhere to send the topics."""
    from integrations.services.notification_channels import list_org_channels, serialize_automation, serialize_channel
    from content_factory.models import NotificationConsentState, ResearchAutomation, ResearchAutomationStatus
    from .founder_journey_cohort import organization_has_website

    channels = list_org_channels(organization)
    automation = ResearchAutomation.objects.filter(organization=organization).order_by("created_at").first()
    enabled = bool(automation and automation.status == ResearchAutomationStatus.ACTIVE)
    if not organization_has_website(organization):
        locked_reason = "website_required"
    elif not (config.connected_slack_user_id
              or any(channel.consent_state == NotificationConsentState.ACTIVE for channel in channels)):
        locked_reason = "delivery_channel_required"
    else:
        locked_reason = ""
    return {
        "passed": enabled and not locked_reason,
        "ready": not locked_reason,
        "enabled": enabled,
        "lockedReason": locked_reason,
        "channels": [
            serialize_channel(channel, primary_channel_id=automation.notification_channel_id if automation else None)
            for channel in channels
        ],
        "automation": serialize_automation(automation),
    }


# Never serve cached run diagnostics from before wallet fields were removed.
_BOOTSTRAP_CACHE_PREFIX = "vibe_bootstrap:private-billing-v1"
# Relevant writes change the state fingerprint (including each run's status,
# approval and delivery phase), so this only bounds the long tail, such as
# semantic clusters. At 20 s nearly every page open missed and paid the 7-8 s
# compute (live reading, 7 Dec 2026).
_BOOTSTRAP_CACHE_DEFAULT_SECONDS = 300


def _bootstrap_cache_seconds() -> int:
    """TTL backstop for the per-org bootstrap cache. 0 disables caching entirely.

    Tunable at runtime via the VIBE_BOOTSTRAP_CACHE_SECONDS env var (e.g. set it to
    0 to disable instantly without a code deploy).
    """
    try:
        return max(0, int(os.environ.get("VIBE_BOOTSTRAP_CACHE_SECONDS", _BOOTSTRAP_CACHE_DEFAULT_SECONDS)))
    except (TypeError, ValueError):
        return _BOOTSTRAP_CACHE_DEFAULT_SECONDS


def _bootstrap_state_fingerprint(organization, company, config) -> str:
    """Cheap DB-derived version string of the org state the bootstrap depends on.

    The cache key embeds this fingerprint so relevant writes invalidate cached
    payloads across workers. No mutation endpoint needs to know the cache exists.

    Uses run created_at/count (not updated_at) deliberately: the ~2.5s status
    poll-sync rewrites runs constantly, and busting on that would defeat the cache
    exactly during active generation. Run status, approval state, resume
    availability and delivery phase are included as a grouped count, so a run
    that finishes, fails, waits for approval or moves to delivery changes the
    key while step-by-step progress writes do not. Live run state is served by the run/status
    endpoints, not the bootstrap, so a <=TTL lag on run-derived bootstrap fields is
    invisible. The TTL backstop bounds staleness for the long tail (semantic
    clusters, profile edits).
    """
    domain = getattr(organization, "domain", "") or ""
    runs = ContentFactoryRun.objects.filter(domain=domain).aggregate(c=Count("id"), m=Max("created_at"))
    run_states = sorted(
        (str(row["status"]), str(row["approval_state"]), bool(row["resume_available"]),
         str(row["delivery_phase"]), row["c"])
        for row in ContentFactoryRun.objects.filter(domain=domain)
        .values("status", "approval_state", "resume_available", "delivery_phase")
        .annotate(c=Count("id"))
    )
    keywords = ResearchedKeyword.objects.filter(organization=organization).aggregate(c=Count("id"), m=Max("metrics_updated_at"))
    feedback = TopicFeedback.objects.filter(organization=organization).aggregate(c=Count("id"), m=Max("updated_at"))
    # Our own publishing changes no run, so an article that goes live or comes off counts by itself.
    articles = WrittenArticle.objects.filter(organization=organization).aggregate(
        c=Count("id"), m=Max("created_at"), live=Count("id", filter=Q(publish_status=ArticlePublishStatus.LIVE)), seen=Max("live_verified_at"))
    # Deleting an article leaves its run's state as it is, and its row too while it is on a website that was disconnected.
    # Keeping one that was just written changes neither of them.
    from founder_articles.publishing import being_written, deleted_runs

    deleted, to_come = deleted_runs(organization).count(), being_written(organization).count()
    baseline_updated = WebsiteBaselineSnapshot.objects.filter(organization=organization).aggregate(m=Max("updated_at"))["m"]
    from content_factory.models import NotificationChannel as _NotificationChannel

    channels = _NotificationChannel.objects.filter(organization=organization).aggregate(c=Count("id"), m=Max("updated_at"))
    # A daily island refresh writes no ResearchedKeyword rows at all, so without
    # these two terms the graph would sit behind the TTL until an unrelated write
    # happened to shift the fingerprint.
    islands = ContentIsland.objects.filter(organization=organization, origin="manual").aggregate(c=Count("id"), m=Max("updated_at"))
    island_members = {"c": None, "m": None}
    if _content_islands_enabled():
        islands = ContentIsland.objects.filter(organization=organization).aggregate(
            c=Count("id"), m=Max("updated_at"), r=Max("region__updated_at")
        )
        island_members = ContentIslandKeyword.objects.filter(island__organization=organization).aggregate(
            c=Count("id"), m=Max("created_at")
        )
    parts = (
        getattr(config, "updated_at", None),
        runs["c"], runs["m"], run_states,
        keywords["c"], keywords["m"],
        feedback["c"], feedback["m"],
        articles["c"], articles["m"], articles["live"], articles["seen"], deleted, to_come,
        channels["c"], channels["m"],
        islands["c"], islands["m"], islands.get("r"),
        island_members["c"], island_members["m"],
        baseline_updated,
        # Already-loaded identity fields (no extra query) so company/profile edits —
        # including the endpoints that mutate then return bootstrap in the same
        # response (avatar upload, company info) — are reflected immediately rather
        # than lagging up to the TTL.
        getattr(company, "name", "") if company is not None else "",
        getattr(company, "domain", "") if company is not None else "",
        getattr(company, "location", "") if company is not None else "",
        getattr(company, "abn", "") if company is not None else "",
        getattr(company, "avatar_url", "") if company is not None else "",
        getattr(organization, "name", ""),
        getattr(organization, "domain", ""),
        getattr(organization, "company_linkedin_url", ""),
        getattr(organization, "competitors", None),
        getattr(organization, "seed_keywords", None),
    )

    def _stamp(value):
        if value is None:
            return ""
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return str(value)

    # Cache backends such as Memcached reject keys over 250 bytes and keys with
    # spaces. The raw fingerprint can contain long keyword arrays, URLs, and
    # company details, which also leak into Django's CacheKeyWarning logs.
    fingerprint = "|".join(_stamp(value) for value in parts)
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()


def _bootstrap_cache_key(context, config, view):
    try:
        organization = context.organization
        user = getattr(getattr(context, "profile", None), "user", None)
        user_id = getattr(user, "id", None)
        company = getattr(context, "company", None)
        fingerprint = _bootstrap_state_fingerprint(organization, company, config)
        return f"{_BOOTSTRAP_CACHE_PREFIX}:{organization.id}:{user_id}:{view}:{fingerprint}"
    except Exception:
        logger.exception(
            "vibe_bootstrap_cache_key_failed org_id=%s",
            getattr(getattr(context, "organization", None), "id", None),
        )
        return None


def _overlay_live_bootstrap_fields(payload, *, context, request, config=None, capabilities=None):
    """Refresh what must be current, or belongs to one person, even on cache hits.

    Optional inputs are reused only within the calling request. Google credentials
    and connect URLs also belong to that authenticated request.
    """
    if not isinstance(payload, dict):
        return payload
    from core.middleware import step_clock
    lap = step_clock(request, "o")
    config = config if config is not None else _get_config(context.organization)
    try:
        google_status = google_baseline_connection_status(context.profile.user, context.organization)
        google_status["connectUrl"] = _google_baseline_connect_url(request, context)
        payload["googleBaselineConnection"] = google_status
    except Exception:
        logger.exception(
            "vibe_bootstrap_google_overlay_failed org_id=%s",
            getattr(getattr(context, "organization", None), "id", None),
        )
    lap("google")
    from .discovery_handoff import pending_selection, selection_request_id
    # A paid child, decline or revoked authority closes the ask even on cached bootstrap reads.
    selection = pending_selection(config)
    payload["pendingTopicSelection"] = None
    if selection:
        source, choices = selection
        payload["pendingTopicSelection"] = {"runId": source.run_id, "candidates": choices,
            "clientRequestId": selection_request_id(source.organization_id, source.run_id)}
    if capabilities is None:
        from .no_website_capabilities import apply_no_website_capabilities
        capabilities = apply_no_website_capabilities(_article_capabilities_for_context(context, config),
            organization=context.organization, config=config)
    from .service_capabilities import project_capabilities
    # The apps offer no article while this says what comes first, and show it with its button.
    from founder_articles.website import before_writing
    from .content_first_article import requires_connected_website, website_first
    payload["articleCapabilities"] = {**project_capabilities(capabilities),  # Recheck even a cached live overlay.
                                      "websiteFirst": before_writing(config) if requires_connected_website() else website_first(config)}
    lap("capabilities")
    # Apps from before 25 December 2026 ask here how the setup of a website is going, and whose screens a startup has.
    # Take both out on 1 July 2027.
    from founder_articles.website import no_older_steps
    from .founder_journey_cohort import public_payload
    website = no_older_steps(getattr(config, "website_connection", None), context.company.pk)
    if website is not None:
        payload["websiteStatus"] = website
    payload["founderJourney"] = public_payload(
        getattr(request, "user", None) or getattr(getattr(context, "profile", None), "user", None))
    lap("older_apps")
    return payload


_BOOTSTRAP_COMPUTE_LOCK_SECONDS = 30
_BOOTSTRAP_COMPUTE_WAIT_SECONDS = 15.0
_BOOTSTRAP_COMPUTE_POLL_SECONDS = 0.1


def _acquire_bootstrap_compute_lock(lock_key) -> bool:
    """True when this request should compute. A cache failure never blocks it."""
    try:
        return bool(cache.add(lock_key, 1, _BOOTSTRAP_COMPUTE_LOCK_SECONDS))
    except Exception:
        logger.exception("vibe_bootstrap_compute_lock_failed")
        return True


def _release_bootstrap_compute_lock(lock_key) -> None:
    try:
        cache.delete(lock_key)
    except Exception:
        logger.exception("vibe_bootstrap_compute_unlock_failed")


def _wait_for_bootstrap_payload(cache_key):
    """Wait for the request already computing this payload; None if it never lands.

    The wait is bounded, so a computing request that dies (its lock then expires)
    only delays the waiter, which then computes for itself.
    """
    deadline = time.monotonic() + _BOOTSTRAP_COMPUTE_WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(_BOOTSTRAP_COMPUTE_POLL_SECONDS)
        try:
            payload = cache.get(cache_key)
        except Exception:
            logger.exception("vibe_bootstrap_compute_wait_failed")
            return None
        if payload is not None:
            return payload
        try:
            if cache.get(f"{cache_key}:computing") is None:
                # The computing request finished without caching (or failed).
                return cache.get(cache_key)
        except Exception:
            return None
    return None


def _serialize_bootstrap(context, request=None, *, view="summary"):
    config = _get_config(context.organization)
    ttl = _bootstrap_cache_seconds()
    cache_key = _bootstrap_cache_key(context, config, view) if ttl > 0 else None

    payload = None
    if cache_key is not None:
        try:
            payload = cache.get(cache_key)
        except Exception:
            logger.exception(
                "vibe_bootstrap_cache_get_failed org_id=%s",
                getattr(context.organization, "id", None),
            )
            payload = None

    # Single flight: when several reads miss together (a page opening fires the
    # bootstrap from more than one place), one computes and the rest wait for
    # its cached answer instead of each paying the multi-second compute.
    lock_key = f"{cache_key}:computing" if cache_key is not None else None
    holds_lock = False
    waited = time.perf_counter()
    if payload is None and lock_key is not None:
        holds_lock = _acquire_bootstrap_compute_lock(lock_key)
        if not holds_lock:
            payload = _wait_for_bootstrap_payload(cache_key)
            if payload is None:
                holds_lock = _acquire_bootstrap_compute_lock(lock_key)

    def mark(name, started):
        if request is not None:
            from core.middleware import add_server_timing
            add_server_timing(request, name, (time.perf_counter() - started) * 1000)

    if cache_key is None:
        mark("cache_off", waited)
    else:
        mark("cache_hit" if payload is not None else "cache_miss", waited)
        if request is not None:
            # A short hash prefix shows whether the state fingerprint changes between reads.
            from core.middleware import add_server_timing
            add_server_timing(request, "cache_ttl", ttl, cache_key.rsplit(":", 1)[-1][:8])
    runs = []
    try:
        capabilities = None
        if payload is None:
            step = time.perf_counter()
            runs = _latest_runs_for_org(context.organization, config=config)
            mark("runs", step)
            step = time.perf_counter()
            payload = _compute_bootstrap_payload(context, request=request, view=view, config=config, latest_runs=runs)
            capabilities = payload.get("articleCapabilities")
            if cache_key is not None:
                try:
                    cache.set(cache_key, payload, ttl)
                except Exception:
                    logger.exception(
                        "vibe_bootstrap_cache_set_failed org_id=%s",
                        getattr(context.organization, "id", None),
                    )

            mark("compute", step)
        # Per-user / per-request fields are always recomputed; never served from cache.
        step = time.perf_counter()
        overlaid = _overlay_live_bootstrap_fields(payload, context=context, request=request, config=config,
            capabilities=capabilities)
        mark("overlay", step)
        return overlaid
    finally:
        if holds_lock:
            _release_bootstrap_compute_lock(lock_key)
        from .bootstrap_run_lifetime import release_projection_runs
        release_projection_runs(runs)


def _article_improvements_payload(context, request=None):
    """The optional checklist is a safe projection, never an admission decision."""
    from .founder_improvements import summary
    receipt = summary(context.organization, user=getattr(request, "user", None))
    return {"articleImprovements": receipt} if receipt is not None else {}


def _compute_bootstrap_payload(context, request=None, *, view="summary", config=None, latest_runs=None):
    from core.middleware import step_clock
    from .founder_journey_cohort import organization_has_website
    lap = step_clock(request, "c")
    compact = view == "summary"
    if config is None:
        config = _get_config(context.organization)
    if latest_runs is None:
        latest_runs = _latest_runs_for_org(context.organization, config=config)
    discovery_topic_runs = _recent_discovery_topic_runs_for_org(context.organization, config=config)
    declined_topic_feedback_all = list_topic_feedback(context.organization, feedback_type="declined", limit=100)
    declined_topic_feedback = declined_topic_feedback_all[:8] if compact else declined_topic_feedback_all
    declined_keyword_keys = {
        normalize_topic_feedback_keyword(item.keyword)
        for item in declined_topic_feedback_all
        if normalize_topic_feedback_keyword(item.keyword)
    }
    titles = _researched_titles(discovery_topic_runs)
    left_out_keyword_keys = declined_keyword_keys | _words_without_titles_yet(context.organization, latest_runs, titles)
    coverage_memory = build_topic_coverage_memory(context.organization, article_limit=100 if compact else None)
    written_memory = _written_topic_memory(context.organization, keyword_limit=500 if compact else None)
    lap("memory")
    topic_candidates = _topic_candidates_from_runs(
        discovery_topic_runs,
        organization=context.organization,
        limit=8 if compact else None,
        declined_keyword_keys=left_out_keyword_keys,
        coverage_memory=coverage_memory,
        written_memory=written_memory,
        each_once=True,
    )
    topic_candidates = _canonicalize_topic_candidate_ids(topic_candidates, namespace="topic")
    lap("topics")
    topic_pillars = _topic_pillars_for_bootstrap(
        context.organization,
        config,
        declined_keyword_keys=left_out_keyword_keys,
        coverage_memory=coverage_memory,
        compact=compact,
        titles=titles,
        each_once=True,
    )
    topic_pillars = _canonicalize_topic_pillars(topic_pillars)
    lap("pillars")
    island_graph = _island_graph_for_bootstrap(context.organization, topic_pillars)
    lap("islands")
    run_mode = "summary" if compact else "full"
    serialized_runs = [_serialize_run(run, context=context, mode=run_mode) for run in latest_runs]
    lap("runs")
    from .no_website_capabilities import apply_no_website_capabilities
    from founder_tools.website_address import public_url, website_revision
    daily_research = _daily_research_check(context.organization, config)
    payload = {
        "company": {
            "id": str(context.company.id),
            "name": context.company.name,
            "domain": context.company.domain,
            **({"publicUrl": public_url(context.organization, config),
                "websiteRevision": website_revision(context.organization, config)}
               if website_revision(context.organization, config) else {}),
            "location": context.company.location,
            "abn": context.company.abn,
            "acn": getattr(context.company, "acn", None),
            "abrVerifiedAt": context.company.abr_verified_at.isoformat() if getattr(context.company, "abr_verified_at", None) else None,
            "registrationVerification": company_registration_status(context.company),
            "avatarUrl": company_avatar_url(context.company),
            "avatar_url": company_avatar_url(context.company),
            "organizationId": context.organization.id,
            "companyLinkedInUrl": context.organization.company_linkedin_url,
        },
        "organization": {
            "id": context.organization.id,
            "name": context.organization.name,
            # Without a website it has a name of ours there, which nobody should read.
            "domain": context.organization.domain if organization_has_website(context.organization) else "",
            "companyLinkedInUrl": context.organization.company_linkedin_url,
            "competitors": context.organization.competitors,
            "seedKeywords": context.organization.seed_keywords,
        },
        "settings": {
            "brandName": config.brand_name,
            "companyContext": config.company_context,
            "articleDeliveryMode": config.article_delivery_mode or "review_draft",
            "githubRepo": config.github_repo,
            "dailyDiscoveryEnabled": daily_research["enabled"],
            "dailyDiscoveryPriority": config.daily_discovery_priority,
            "defaultTimezone": config.default_timezone,
            "authors": normalize_authors(config.authors),
            "defaultAuthorId": str(config.default_author_id or ""),
            "articleVoice": article_voice_payload(getattr(config, "pillar_strategy", None)),
        },
        "startupProfile": _serialize_startup_profile(context.organization),
        **_article_improvements_payload(context, request),
        "websiteBaseline": _serialize_baseline_snapshot(_latest_baseline_snapshot(context.organization), config, compact=compact),
        "checks": {"dailyAutomation": daily_research},
        "articleCapabilities": apply_no_website_capabilities(_article_capabilities_for_context(context, config),
            organization=context.organization, config=config),
        "latestRuns": serialized_runs,
        "topicCandidates": topic_candidates,
        "topicPillars": topic_pillars,
        **({"islandGraph": island_graph} if island_graph is not None else {}),
        "declinedTopicFeedback": [serialize_topic_feedback(item) for item in declined_topic_feedback],
        "draftArticles": _recent_article_drafts(context.organization, scan_limit=20 if compact else 50, loaded_runs=latest_runs),
        "writtenTopics": _recent_written_topics(context.organization),
        "hasCompletedArticleFlow": _article_generation_history_exists(context.organization, latest_runs),
    }
    lap("payload")
    return payload


class _TimedVibeResponse(Response):
    """Measure the first negotiated rendering without serializing a second time."""

    @property
    def rendered_content(self):
        if not hasattr(self, "_vibe_encoded_content"):
            content = super().rendered_content
            self._vibe_encoded_content = content
            elapsed_ms = (time.perf_counter() - self._vibe_started_at) * 1000
            payload_bytes = len(content)
            logger.info(
                "vibe_marketing_response metric=%s view=%s status=%s bytes=%s duration_ms=%.1f",
                self._vibe_metric_name, self._vibe_view or "", self.status_code, payload_bytes, elapsed_ms,
            )
            self["Server-Timing"] = f"{self._vibe_metric_name};dur={elapsed_ms:.1f}"
            self["X-MLAI-Serialize-MS"] = f"{elapsed_ms:.1f}"
            self["X-MLAI-Payload-Bytes"] = str(payload_bytes)
        return self._vibe_encoded_content


def _timed_vibe_response(payload, *, started_at, metric_name, view=None, response_status=status.HTTP_200_OK):
    response = _TimedVibeResponse(payload, status=response_status)
    response._vibe_started_at = started_at
    response._vibe_metric_name = metric_name
    response._vibe_view = view
    if view:
        response["X-MLAI-View"] = str(view)
    return response


def _article_capabilities_for_context(context, config):
    """What this startup may start now, and what it costs."""
    from .first_article_entitlement import entitlement_state
    user = getattr(getattr(context, "profile", None), "user", None)
    return article_capabilities(domain=context.organization.domain, user=user,
                                first_article=entitlement_state(context.organization, user, config=config))


def _content_factory_headers():
    headers = {"Content-Type": "application/json"}
    api_key = getattr(settings, "CONTENT_FACTORY_API_KEY", None)
    if api_key:
        headers["X-API-KEY"] = api_key
    return headers


def _content_factory_remote_config():
    base_url = str(getattr(settings, "CONTENT_FACTORY_URL", "") or "").strip().rstrip("/")
    api_key_configured = bool(getattr(settings, "CONTENT_FACTORY_API_KEY", None))
    is_local_env = bool(getattr(settings, "IS_LOCAL_ENV", False))
    enabled = bool(base_url and (api_key_configured or not is_local_env))
    return {
        "base_url": base_url,
        "api_key_configured": api_key_configured,
        "is_local_env": is_local_env,
        "enabled": enabled,
    }


def _content_factory_unavailable_message(config):
    if not config["base_url"]:
        return "CONTENT_FACTORY_URL is not configured."
    if config["is_local_env"] and not config["api_key_configured"]:
        return "CONTENT_FACTORY_API_KEY is not configured for this local environment."
    return "Content Factory remote calls are not enabled."


def _content_factory_diagnostics(config, **extra):
    diagnostics = {
        "content_factory_url_configured": bool(config["base_url"]),
        "content_factory_api_key_configured": bool(config["api_key_configured"]),
        "content_factory_remote_enabled": bool(config["enabled"]),
        "is_local_env": bool(config["is_local_env"]),
    }
    diagnostics.update({key: value for key, value in extra.items() if value is not None})
    return diagnostics


def _is_retryable_sqlite_lock(exc):
    return connection.vendor == "sqlite" and "database is locked" in str(exc).lower()


def _friendly_content_factory_error(*, workflow, detail="", unavailable=False):
    if workflow == "startup_autofill" and unavailable:
        return "AI fill is unavailable. Check the Content Factory backend and try again."
    if detail:
        return str(detail)
    return "Content Factory worker is unavailable. Please try again."


def content_factory_refusal_code(response_payload):
    """The ``error_code`` a Content Factory refusal carries, wherever its body nests it.

    FastAPI wraps an HTTPException body in ``detail``; some refusals put the
    code inside an ``error`` object. Returns '' when no code is present.

    Never returns ``dispatch_rejected``: only Content Factory's explicit keyed
    rejection (``code`` in the refusal body) proves no run owns the identity,
    and the dispatch outbox refunds on that code. A body that merely names it
    as an ``error_code`` must not release a refund while the dispatch is
    unresolved.
    """
    if not isinstance(response_payload, dict):
        return ""
    for candidate in (response_payload, response_payload.get("detail"), response_payload.get("error")):
        if isinstance(candidate, dict):
            code = candidate.get("error_code")
            if isinstance(code, str) and code.strip():
                code = code.strip()[:100]
                return "" if code == "dispatch_rejected" else code
    return ""


def _blocked_worker_payload(*, workflow, detail="", technical_error="", status_code=None, response_payload=None, retryable=True, diagnostics=None):
    friendly = _friendly_content_factory_error(workflow=workflow, detail=detail, unavailable=True)
    payload_diagnostics = {
        "technical_error": str(technical_error or detail or ""),
        "retryable": retryable,
    }
    if isinstance(diagnostics, dict):
        payload_diagnostics.update(diagnostics)
    if status_code is not None:
        payload_diagnostics["content_factory_status_code"] = status_code
    if response_payload is not None:
        payload_diagnostics["content_factory_response"] = response_payload
    return {
        "status": ContentFactoryRunStatus.BLOCKED,
        "error": friendly,
        "errors": [friendly],
        "message": friendly,
        "diagnostics": payload_diagnostics,
        "retryable": retryable,
        "content_factory_dispatch_blocked": True,
    }


def _status_poll_unavailable_payload(*, workflow, technical_error="", status_code=None, response_payload=None, diagnostics=None):
    payload_diagnostics = {
        "technical_error": str(technical_error or ""),
        "retryable": True,
        "status_poll_unavailable": True,
    }
    if isinstance(diagnostics, dict):
        payload_diagnostics.update(diagnostics)
    if status_code is not None:
        payload_diagnostics["content_factory_status_code"] = status_code
    if response_payload is not None:
        payload_diagnostics["content_factory_response"] = response_payload
    return {
        "statusPollUnavailable": True,
        "error": str(technical_error or "Content Factory status polling is temporarily unavailable."),
        "errors": [str(technical_error or "Content Factory status polling is temporarily unavailable.")],
        "diagnostics": payload_diagnostics,
        "retryable": True,
        "workflow": workflow,
    }


def _is_status_poll_unavailable_payload(remote_data):
    return isinstance(remote_data, dict) and remote_data.get("statusPollUnavailable") is True


def _block_startup_autofill_on_status_poll_unavailable(run, remote_data):
    if not run or run.workflow != "startup_autofill":
        return run
    payload = _blocked_worker_payload(
        workflow=run.workflow,
        technical_error=str((remote_data or {}).get("error") or ""),
        diagnostics=(remote_data or {}).get("diagnostics") if isinstance(remote_data, dict) else None,
    )
    result = dict(run.result or {})
    result.update(
        {
            "error": payload["error"],
            "errors": payload["errors"],
            "diagnostics": payload["diagnostics"],
            "retryable": payload["retryable"],
        }
    )
    run.status = ContentFactoryRunStatus.BLOCKED
    run.error = payload["error"]
    run.result = result
    run.save(update_fields=["status", "error", "result", "updated_at"])
    return run


# A transient status-poll outage (a network blip or a brief content-factory 5xx)
# must not terminate a startup_autofill run the worker is still driving. The
# content-factory worker mirrors step progress straight into this service
# (PUT /api/content-factory/runs/{id}); that snapshot sync skips no-op writes, so
# a fresh run/step timestamp is reliable proof the run is still advancing even
# while content-factory's status endpoint is momentarily unreachable. We only
# fall through to blocking once the worker has been silent past this window,
# which sits above the frontend's 10-minute "status unavailable" notice so the
# soft, keep-polling warning always surfaces before any hard, terminal block.
STARTUP_AUTOFILL_STATUS_POLL_BLOCK_AFTER = timedelta(minutes=15)


def _startup_autofill_latest_progress_at(run):
    """Most recent moment the worker reported progress for ``run``.

    Combines the run's last genuine update (``_sync_content_factory_run_snapshot``
    skips no-op saves, so ``updated_at`` only advances on real change) with the
    freshest per-step start/finish timestamp, falling back to when the run was
    created so a just-dispatched run still counts as fresh.
    """
    candidates = [run.updated_at, run.created_at]
    for step in run.steps.all():
        candidates.append(step.started_at)
        candidates.append(step.completed_at)
    stamps = [stamp for stamp in candidates if stamp is not None]
    return max(stamps) if stamps else None


def _startup_autofill_run_recently_progressed(run, *, now=None):
    """True while the worker is still mirroring progress for ``run``.

    Used to decide whether a transient status-poll failure should be allowed to
    terminate the run: an actively-progressing run must never be blocked by a
    single unreachable status poll.
    """
    latest = _startup_autofill_latest_progress_at(run)
    if latest is None:
        return False
    now = now or timezone.now()
    return (now - latest) <= STARTUP_AUTOFILL_STATUS_POLL_BLOCK_AFTER


def _resolve_startup_autofill_status_poll_unavailable(run, remote_data):
    """Decide how a transient status-poll outage affects a startup_autofill run.

    While the worker is still mirroring progress we keep the in-flight running
    state so the frontend keeps polling; only a worker that has gone silent past
    ``STARTUP_AUTOFILL_STATUS_POLL_BLOCK_AFTER`` falls through to a blocked run.
    """
    if not run or run.workflow != "startup_autofill":
        return run
    if _startup_autofill_run_recently_progressed(run):
        logger.info(
            "content_factory_status_poll_unavailable_kept_running run_id=%s workflow=%s status=%s last_progress_at=%s",
            run.run_id,
            run.workflow,
            run.status,
            _startup_autofill_latest_progress_at(run),
        )
        return run
    return _block_startup_autofill_on_status_poll_unavailable(run, remote_data)


def _parse_remote_datetime(value):
    if not value:
        return None
    parsed = parse_datetime(str(value))
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, datetime_timezone.utc)
    return parsed


def _run_result_from_remote(remote_data):
    from content_factory.run_state import merge_reliability_fields

    if not isinstance(remote_data, dict):
        return {}
    result = remote_data.get("result")
    if isinstance(result, dict):
        merged = dict(result)
    else:
        merged = {}
    for key in (
        "island_research",
        "suggested_islands",
        "keyword_count",
        "market",
        "source",
        "researched_at",
        "warnings",
        "errors",
        "error",
        "error_code",
        "blocking_reason",
        "blockingReason",
        "blocking_code",
        "blockingCode",
        "message",
        "diagnostics",
        "retryable",
        "source_run_id",
        "sourceRunId",
        "recovery",
        "stale",
        "stale_reason",
        "retry_available",
        "content_factory_dispatch_blocked",
        "queue_name",
        "queued_at",
        "resume_generation",
        "resumeGeneration",
        "attempt_number",
        "attemptNumber",
        "is_current_attempt",
        "isCurrentAttempt",
        "current_step",
        "currentStep",
        "failure_step",
        "failureStep",
        "failed_step",
        "failedStep",
        "failed_phase",
        "failedPhase",
        "failure_kind",
        "failureKind",
        "step_states",
        "stepStates",
        "worker_queue",
        "content_island",
        "contentIsland",
        "content_island_slug",
        "contentIslandSlug",
        "content_island_name",
        "contentIslandName",
        "content_island_keyword",
        "contentIslandKeyword",
        "content_island_icon_key",
        "contentIslandIconKey",
        "content_island_color_key",
        "content_island_context",
        "contentIslandColorKey",
    ):
        if remote_data.get(key) is not None and merged.get(key) is None:
            merged[key] = remote_data.get(key)
    if not merged and remote_data:
        merged = dict(remote_data)
    if not merged.get("error_code") and isinstance(merged.get("error"), dict):
        # A refusal stored as an error object keeps its code where the
        # registry and journey read it. Never replaces a code already present.
        code = content_factory_refusal_code({"error": merged["error"]})
        if code:
            merged["error_code"] = code
    # The execution envelope is authoritative even when the worker's nested
    # result omits it. Polling must retain the same fence as service callbacks.
    return merge_reliability_fields(merged, remote_data)


def _merge_job_billing_into_run_request(run, payload=None) -> None:
    """Carry a ContentFactoryJob's recorded Roo-points charge onto the run's run_request when missing.

    The article-generation service records the charge on the ContentFactoryJob (billing_status +
    billing_ledger_id, keyed by client_request_id) at charge time, but content-factory syncs the article
    run back WITHOUT the web ``roo_points_*`` fields, so a paid article's run can look unpaid. Mirror the
    job's billing onto the run_request so the payment link is persisted at run materialization. Additive
    only: never overwrites an existing authorization, only fills it in from a real (charged/reused) job
    charge. Best-effort; never raises.

    ``payload`` is the request this run was started with. When it carries the same charge, its own words
    are kept: research is not an article, and every later report of a worker that repeats what it was
    sent is refused while the run says something else.
    """
    try:
        run_request = run.run_request if isinstance(getattr(run, "run_request", None), dict) else {}
        if run_request.get("roo_points_authorized") and run_request.get("roo_points_ledger_id"):
            return  # run already carries its own authorization

        from content_factory.models import ContentFactoryJob

        job = ContentFactoryJob.objects.filter(job_id=run.run_id).first()
        if job is None:
            return
        billing_status = str(getattr(job, "billing_status", "") or "").strip()
        ledger_id = getattr(job, "billing_ledger_id", None)
        if billing_status not in {"charged", "reused"} or not ledger_id:
            return

        domain = str(getattr(run, "domain", "") or run_request.get("domain") or "").strip()
        merged = dict(run_request)
        own = {key: value for key, value in (payload or {}).items() if key.startswith("roo_points_")}
        if str(own.get("roo_points_ledger_id") or "") == str(ledger_id):
            merged.update(own)
        else:
            merged.update(
                build_roo_points_authorization_payload(
                    domain=domain,
                    action=CONTENT_FACTORY_ACTION_ARTICLE_GENERATION,
                    cost_points=int(getattr(job, "billing_amount", 0) or 0)
                    or get_content_factory_article_cost_points(domain),
                    required_points=get_content_factory_ai_agent_required_points(domain),
                    current_balance=None,
                    billing_status=billing_status,
                    ledger_id=ledger_id,
                )
            )
        job_crid = str(getattr(job, "client_request_id", "") or "").strip()
        if job_crid and not merged.get("client_request_id"):
            merged["client_request_id"] = job_crid
        if merged != run_request:
            run.run_request = merged
            run.save(update_fields=["run_request", "updated_at"])
    except Exception:  # pragma: no cover - best-effort enrichment
        logger.warning(
            "Failed to merge job billing into run_request for %s",
            getattr(run, "run_id", "?"),
            exc_info=True,
        )


def _persist_web_article_billing_to_job(run, payload) -> None:
    """Stamp an article's Roo-points charge onto its durable ContentFactoryJob.

    The charge lives on ``run_request``, which content-factory's reports may leave out. The job keeps
    it where no report can reach it, so points can always be given back to the charge they came from.

    Additive only: never downgrades an existing charged/reused job, and never makes a refunded charge
    look paid again. Best-effort; never raises.
    """
    from content_factory.models import ContentFactoryJob
    try:
        billing_status = str((payload or {}).get("roo_points_billing_status") or "").strip()
        ledger_id = (payload or {}).get("roo_points_ledger_id")
        if billing_status not in {"charged", "reused"} or ledger_id in (None, ""):
            return
        try:
            ledger_id_int = int(ledger_id)
        except (TypeError, ValueError):
            return
        crid = str((payload or {}).get("client_request_id") or "").strip()
        try:
            cost_points = int((payload or {}).get("roo_points_cost") or 0)
        except (TypeError, ValueError):
            cost_points = 0
        from roo.models import Ledger
        if Ledger.objects.filter(kind="REFUND", refund_of_id=ledger_id_int).exists():
            return  # The answer to an order can come after its points went back. They stay back.
        job, created = ContentFactoryJob.objects.get_or_create(
            job_id=run.run_id,
            defaults={
                "domain": run.domain or (payload or {}).get("domain") or "",
                "slack_user_id": run.slack_user_id or "",
                "status": run.status or "queued",
                "client_request_id": crid or None,
                "billing_source_job_id": run.run_id,
                "billing_amount": cost_points,
                "billing_status": billing_status,
                "billing_ledger_id": ledger_id_int,
            },
        )
        if created:
            return
        update_fields = []
        if crid and job.client_request_id != crid:
            job.client_request_id = crid
            update_fields.append("client_request_id")
        # Only fill in billing when the job isn't already carrying a real charge.
        if str(job.billing_status or "").strip() not in {"charged", "reused"}:
            job.billing_status = billing_status
            update_fields.append("billing_status")
            if not job.billing_ledger_id:
                job.billing_ledger_id = ledger_id_int
                update_fields.append("billing_ledger")
            if not job.billing_amount and cost_points:
                job.billing_amount = cost_points
                update_fields.append("billing_amount")
            if not str(job.billing_source_job_id or "").strip():
                job.billing_source_job_id = run.run_id
                update_fields.append("billing_source_job_id")
        if update_fields:
            job.save(update_fields=[*update_fields, "updated_at"])
    except Exception:  # pragma: no cover - best-effort enrichment
        logger.warning(
            "Failed to persist web article billing to job for %s",
            getattr(run, "run_id", "?"),
            exc_info=True,
        )


def _create_local_run(*, workflow, domain, github_repo="", actor_id="", payload=None, remote_data=None, fallback_run_id="", intake_org=None):
    remote_data = sanitize_json_for_postgres(remote_data or {})
    payload = sanitize_json_for_postgres(payload or {})
    # A dispatch-key lookup acknowledges identity after a lost response. It is
    # not a worker snapshot: its status omits linked repair/evidence fields and
    # can already lag callbacks. Never replace those callbacks with this receipt.
    recovered_by_key = remote_data.get("dispatch_recovered_by_key") is True
    projection = {} if recovered_by_key else remote_data
    run_id = str(remote_data.get("run_id") or remote_data.get("job_id") or remote_data.get("task_id") or "")
    if not run_id:
        # Key the provisional record by the dispatch token (client_request_id)
        # so a later callback/key-lookup can bind it to the real remote run —
        # an invented id can never be reconciled and becomes a ghost.
        run_id = str(fallback_run_id or "").strip() or f"vibe-marketing-{workflow}-{uuid.uuid4().hex[:12]}"
    from .website_research import run_owner
    owner = {"organization": intake_org} if intake_org is not None else run_owner(payload, workflow)
    return _save_run_receipt(owner=owner, payload=payload, workflow=workflow, run_id=run_id, domain=domain,
                             github_repo=github_repo, actor_id=actor_id, projection=projection, remote_data=remote_data)


def _save_run_receipt(*, owner, payload, workflow, run_id, domain, github_repo, actor_id, projection, remote_data):
    if owner:
        with transaction.atomic():
            return _merge_run_receipt(ContentFactoryRun.objects.select_for_update(), owner, payload, workflow,
                                      run_id, domain, github_repo, actor_id, projection, remote_data)
    return _merge_run_receipt(ContentFactoryRun.objects, owner, payload, workflow, run_id, domain, github_repo,
                              actor_id, projection, remote_data)


def _merge_run_receipt(rows, owner, payload, workflow, run_id, domain, github_repo, actor_id, projection, remote_data):
    run, _created = rows.get_or_create(
        run_id=run_id,
        defaults={
            **owner,
            "workflow": workflow,
            "domain": domain,
            "github_repo": github_repo or "",
            "slack_user_id": actor_id,
            "status": _normalize_remote_run_status(projection.get("status")),
            "current_step": projection.get("current_step") or projection.get("step") or "queued",
            "run_request": payload or {},
            "result": _merge_django_owned_article_result({}, _run_result_from_remote(projection)),
            "error": str(projection.get("error") or ""),
        },
    )
    intake_org = owner.get("organization")
    if not _created and intake_org is not None:
        # A callback can win this race. A host can also be reassigned while
        # delivery is in flight. Never infer tenancy from today's domain.
        original = run.run_request or {}
        if (run.organization_id != intake_org.pk or run.workflow != workflow or
                any(original.get(key) != payload.get(key) for key in
                    ("client_request_id", "intake_lookup_id", "website_revision", "public_url"))):
            raise ValueError("Startup lookup scope changed.")
        # Keep callback progress and supplement only the server-owned request.
        ContentFactoryRun.objects.filter(pk=run.pk).update(run_request={**original, **payload})
        run.refresh_from_db()
        return run
    if "organization_id" in owner and str(run.organization_id) != str(owner["organization_id"]):
        raise ValueError("The worker returned a run for another startup.")
    if not _created:
        if owner:
            if (run.workflow != workflow or run.domain != domain or
                    (run.run_request or {}).get("client_request_id") not in (None, payload.get("client_request_id"))):
                raise ValueError("The returned run belongs to a different request.")
            # A callback can create the row before the dispatch response. Its snapshot
            # lacks the backend's quota stamp and submitted draft fingerprint.
            run.run_request = {**(run.run_request or {}), **payload}
        run.workflow = run.workflow or workflow
        run.domain = run.domain or domain
        run.github_repo = run.github_repo or github_repo or ""
        run.slack_user_id = run.slack_user_id or actor_id
        run.run_request = run.run_request or payload or {}
        update_fields = ["workflow", "domain", "github_repo", "slack_user_id", "run_request", "updated_at"]
        # The answer to its order doesn't start an article again that was stopped in the meantime.
        stopped = run.status == ContentFactoryRunStatus.CANCELLED and run.workflow in ARTICLE_WORKFLOWS
        callback_ahead = owner and (run.status in {"blocked", "cancelled", "failed", "completed", "denied"}
                                    or (run.status == "running" and projection.get("status") == "queued"))
        if projection and not stopped and not callback_ahead:
            run.status = _normalize_remote_run_status(remote_data.get("status") or run.status)
            run.current_step = remote_data.get("current_step") or remote_data.get("step") or run.current_step or "queued"
            remote_result = _run_result_from_remote(remote_data)
            if remote_result:
                run.result = _merge_django_owned_article_result(run.result, remote_result)
            run.error = str(remote_data.get("error") or "")
            update_fields.extend(["status", "current_step", "result", "error"])
        run.save(update_fields=list(dict.fromkeys(update_fields)))
    # Persist the billing link both ways: the charge that came with the payload goes onto the durable
    # job, and the job's own charge goes onto a run_request that came back from content-factory without it.
    _persist_web_article_billing_to_job(run, payload)
    _merge_job_billing_into_run_request(run, payload)
    return run


def _call_content_factory_run_status(run_id, *, workflow=""):
    require_unlocked_remote_call()
    remote_config = _content_factory_remote_config()
    if not remote_config["enabled"]:
        technical_error = _content_factory_unavailable_message(remote_config)
        logger.warning(
            "content_factory_status_poll_blocked run_id=%s workflow=%s reason=%s url_configured=%s api_key_configured=%s is_local_env=%s",
            run_id,
            workflow,
            technical_error,
            bool(remote_config["base_url"]),
            bool(remote_config["api_key_configured"]),
            bool(remote_config["is_local_env"]),
        )
        return _blocked_worker_payload(
            workflow=workflow,
            technical_error=technical_error,
            diagnostics=_content_factory_diagnostics(remote_config, run_id=run_id, workflow=workflow),
            retryable=True,
        )

    try:
        response = http_client.get(
            f"{remote_config['base_url']}/api/runs/{run_id}", headers=_content_factory_headers(), timeout=(3, 15),
        )
    except http_client.RequestException as exc:
        logger.warning(
            "content_factory_status_poll_unavailable run_id=%s workflow=%s reason=request_exception error=%s",
            run_id,
            workflow,
            exc,
        )
        return _status_poll_unavailable_payload(
            workflow=workflow,
            technical_error=str(exc),
            diagnostics=_content_factory_diagnostics(remote_config, run_id=run_id, workflow=workflow),
        )

    if response.status_code == 200:
        return sanitize_json_for_postgres(response.json() if response.content else {})
    if response.status_code == 404:
        detail = f"Content Factory run {run_id} was not found."
        logger.warning(
            "content_factory_status_poll_blocked run_id=%s workflow=%s status_code=404",
            run_id,
            workflow,
        )
        return _blocked_worker_payload(
            workflow=workflow,
            detail=detail,
            technical_error=detail,
            status_code=response.status_code,
            diagnostics=_content_factory_diagnostics(remote_config, run_id=run_id, workflow=workflow),
            retryable=False,
        )

    try:
        response_payload = response.json()
    except Exception:
        response_payload = {}
    response_payload = sanitize_json_for_postgres(response_payload)
    detail = sanitize_json_for_postgres(response_payload.get("detail") or response_payload.get("error") or response.text)
    if response.status_code >= 500:
        logger.warning(
            "content_factory_status_poll_unavailable run_id=%s workflow=%s status_code=%s",
            run_id,
            workflow,
            response.status_code,
        )
        return _status_poll_unavailable_payload(
            workflow=workflow,
            technical_error=str(detail or f"Content Factory returned {response.status_code}."),
            status_code=response.status_code,
            response_payload=response_payload,
            diagnostics=_content_factory_diagnostics(remote_config, run_id=run_id, workflow=workflow),
        )
    logger.warning(
        "content_factory_status_poll_blocked run_id=%s workflow=%s status_code=%s",
        run_id,
        workflow,
        response.status_code,
    )
    return _blocked_worker_payload(
        workflow=workflow,
        detail=str(detail or f"Content Factory returned {response.status_code}."),
        technical_error=str(detail or f"Content Factory returned {response.status_code}."),
        status_code=response.status_code,
        response_payload=response_payload,
        diagnostics=_content_factory_diagnostics(remote_config, run_id=run_id, workflow=workflow),
        retryable=False,
    )


def _sync_steps_from_remote(run, remote_data):
    remote_data = sanitize_json_for_postgres(remote_data if isinstance(remote_data, dict) else {})
    raw_steps = remote_data.get("steps") or remote_data.get("step_states")
    if not raw_steps:
        return

    if isinstance(raw_steps, dict):
        items = list(raw_steps.items())
    elif isinstance(raw_steps, list):
        items = []
        for index, raw_step in enumerate(raw_steps):
            if not isinstance(raw_step, dict):
                continue
            key = str(raw_step.get("key") or raw_step.get("step_key") or raw_step.get("name") or f"step_{index}").strip()
            if key:
                items.append((key, raw_step))
    else:
        return

    seen = []
    for index, (step_key, raw_step) in enumerate(items):
        if not isinstance(raw_step, dict):
            continue
        step_key = str(step_key or "").strip()
        if not step_key:
            continue
        seen.append(step_key)
        artifacts = raw_step.get("artifacts") or []
        if not isinstance(artifacts, list):
            artifacts = []
        ContentFactoryRunStep.objects.update_or_create(
            run=run,
            step_key=step_key,
            defaults={
                "display_order": index,
                "required": bool(raw_step.get("required", True)),
                "status": _normalize_remote_step_status(raw_step.get("status")),
                "attempts": int(raw_step.get("attempts") or len(raw_step.get("attempt_history") or []) or 0),
                "message": str(raw_step.get("message") or ""),
                "error": str(raw_step.get("error") or ""),
                "started_at": _parse_remote_datetime(raw_step.get("started_at") or raw_step.get("startedAt")),
                "completed_at": _parse_remote_datetime(raw_step.get("completed_at") or raw_step.get("completedAt")),
                "latest_attempt_path": str(raw_step.get("latest_attempt_path") or ""),
                "artifacts": artifacts,
            },
        )
    if seen and run.step_order != seen:
        run.step_order = seen


def _sync_local_run_from_remote(run, remote_data):
    from content_factory.run_state import stale_execution_event
    from .first_article_entitlement import settle_entitlement_for_run
    from .portable_drafts import portable_run_update_allowed
    if not isinstance(remote_data, dict) or not remote_data:
        return run
    if run.workflow in ARTICLE_WORKFLOWS and not portable_run_update_allowed(run, remote_data):
        return run
    with transaction.atomic():
        ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        run.refresh_from_db()
        if stale_execution_event(run.result, remote_data, saved_status=run.status):
            return run
        run = _sync_local_run_from_remote_locked(run, remote_data)
    # After the run lock is released: a mirrored delivery consumes the free first article.
    settle_entitlement_for_run(run)
    return run


def _sync_local_run_from_remote_locked(run, remote_data):
    remote_data = sanitize_json_for_postgres(remote_data)

    original_snapshot = {
        "workflow": run.workflow,
        "status": run.status,
        "current_step": run.current_step,
        "artifact_root": run.artifact_root,
        "step_order": list(run.step_order or []),
        "acceptance_summary": copy.deepcopy(run.acceptance_summary),
        "verification_summary": copy.deepcopy(run.verification_summary),
        "approval_state": run.approval_state,
        "resume_available": run.resume_available,
        "result": copy.deepcopy(run.result),
        "error": run.error,
    }
    result = _run_result_from_remote(remote_data)
    remote_status = _normalize_remote_run_status(remote_data.get("status") or result.get("status") or run.status)
    if run.status == ContentFactoryRunStatus.CANCELLED and remote_status != ContentFactoryRunStatus.CANCELLED:
        return run
    if run.status in FAILED_RUN_STATUSES and remote_status in RUNNING_RUN_STATUSES:
        # Only an article comes back by itself: the worker tries it again.
        tried_again = active_retry_signal(remote_data, result) or (
            type(remote_data.get("generation")) is int and remote_data["generation"] > int((run.result or {}).get("generation", -1))
        )
        if run.workflow not in ARTICLE_WORKFLOWS or not tried_again:
            return run

    run.status = remote_status
    run.current_step = str(remote_data.get("current_step") or remote_data.get("step") or run.current_step or "")
    run.artifact_root = str(remote_data.get("artifact_root") or run.artifact_root or "")
    if isinstance(remote_data.get("acceptance_summary"), dict):
        run.acceptance_summary = remote_data["acceptance_summary"]
    if isinstance(remote_data.get("verification"), dict):
        run.verification_summary = remote_data["verification"]
    if remote_data.get("approval_state"):
        run.approval_state = str(remote_data.get("approval_state"))
    if remote_data.get("resume_available") is not None:
        run.resume_available = bool(remote_data.get("resume_available"))
    if remote_data.get("workflow") and not run.workflow:
        run.workflow = str(remote_data.get("workflow"))
    if remote_data.get("error"):
        run.error = str(remote_data.get("error"))
    elif run.status not in {ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.BLOCKED}:
        run.error = ""
    if result:
        result = _merge_django_owned_article_result(run.result, result)
        if remote_status in RUNNING_RUN_STATUSES:
            result = clear_obsolete_active_run_blockers(
                result,
                active_status=remote_status,
                current_step=run.current_step,
            )
        run.result = result
    elif remote_status in RUNNING_RUN_STATUSES:
        # An active snapshot with no result is still authoritative. If cleanup
        # removes every stale blocker, persist the empty mapping instead of
        # leaving the previous terminal result attached to the running run.
        run.result = clear_obsolete_active_run_blockers(
            run.result,
            active_status=remote_status,
            current_step=run.current_step,
        )
    _sync_steps_from_remote(run, remote_data)
    next_snapshot = {
        "workflow": run.workflow,
        "status": run.status,
        "current_step": run.current_step,
        "artifact_root": run.artifact_root,
        "step_order": list(run.step_order or []),
        "acceptance_summary": run.acceptance_summary,
        "verification_summary": run.verification_summary,
        "approval_state": run.approval_state,
        "resume_available": run.resume_available,
        "result": run.result,
        "error": run.error,
    }
    if next_snapshot == original_snapshot:
        return run
    run.save(
        update_fields=[
            "workflow",
            "status",
            "current_step",
            "artifact_root",
            "step_order",
            "acceptance_summary",
            "verification_summary",
            "approval_state",
            "resume_available",
            "result",
            "error",
            "updated_at",
        ]
    )
    _persist_completed_article_memory_if_possible(run)
    return run


CONTENT_FACTORY_DISPATCH_MAX_POST_ATTEMPTS = 2
# How long a provisional (token-keyed) run must age before a confirmed-absent
# key lookup may fail it and release the withheld refund. Covers the race where
# an overloaded content-factory processes the timed-out POST seconds later.
CONTENT_FACTORY_DISPATCH_ABSENT_GRACE_SECONDS = 180


def _mint_dispatch_client_request_id(workflow) -> str:
    # Bounded well under 100 chars: the key lands in Ledger.reference_id and
    # ContentFactoryJob.client_request_id, both varchar(100) (see mlai#548).
    workflow_trace = re.sub(r"[^a-z0-9_-]+", "", str(workflow or "run").lower())[:24] or "run"
    return f"vibe-dispatch:{workflow_trace}:{uuid.uuid4().hex}"


def _lookup_content_factory_dispatch_by_key(remote_config, client_request_id):
    """Resolve a dispatch whose response was lost, by its idempotency key.

    Returns ``(outcome, payload)`` with outcome one of:
    - ``"started"`` — the run exists (payload carries run_id); adopt it.
    - ``"not_received"`` — the lookup endpoint has no record of this key.
    - ``"received_not_started"`` — the key has a failed dispatch receipt.
    - ``"rejected"`` — backend authorization refused the dispatch.
    - ``"unknown"`` — cannot prove either way (lookup unreachable, key still
      mid-claim, or an old content-factory without the lookup endpoint).
    The three confirmed no-work outcomes retain the existing refund policy.
    """
    key = str(client_request_id or "").strip()
    if not key:
        return "unknown", {}
    try:
        response = http_client.get(
            f"{remote_config['base_url']}/api/runs/lookup",
            params={"client_request_id": key},
            headers=_content_factory_headers(),
            timeout=(3, 5),
        )
    except http_client.RequestException as exc:
        return "unknown", {"error": str(exc)}
    if response.status_code == 200:
        try:
            payload = sanitize_json_for_postgres(response.json() if response.content else {}) or {}
        except Exception:
            return "unknown", {}
        if not isinstance(payload, dict):
            return "unknown", {}
        key_status = str(payload.get("key_status") or "").strip()
        if key_status == "dispatched" and str(payload.get("run_id") or "").strip():
            return "started", payload
        if key_status == "failed":
            return "rejected" if str(payload.get("error") or "").startswith("backend_rejected:") else "received_not_started", payload
        # "claimed": a dispatch is (or died) mid-flight — not provable either way.
        return "unknown", payload
    if response.status_code == 404:
        try:
            detail = str((response.json() or {}).get("detail") or "")
        except Exception:
            detail = ""
        # Only the lookup endpoint's own 404 proves the key was never claimed.
        # A content-factory WITHOUT the endpoint routes this path to
        # /api/runs/{run_id} ("Run not found") — that proves nothing.
        if "client_request_id" in detail:
            return "not_received", {"detail": detail}
        return "unknown", {"status_code": 404, "detail": detail}
    return "unknown", {"status_code": response.status_code}


def _run_pending_remote_dispatch(run) -> bool:
    """True for a provisional run awaiting dispatch resolution: still keyed by
    its dispatch token and stamped for resolution at dispatch time."""
    if not run_is_dispatch_token_keyed(run):
        return False
    run_request = run.run_request if isinstance(run.run_request, dict) else {}
    return bool(run_request.get("dispatch_pending_resolution"))


def _process_pending_dispatch_refund(run) -> None:
    """Settle the original spend; transient errors retain its scheduled retry."""
    try:
        with transaction.atomic():
            current = ContentFactoryRun.objects.select_for_update().filter(pk=run.pk).first()
            if current is None or current.status not in {"failed", "cancelled"}:
                return
            run_request = dict(current.run_request or {})
            stash = run_request.get("pending_billing_refund")
            result = dict(current.result or {})
            if not isinstance(stash, dict) or not stash or result.get("dispatch_refund_processed"):
                return
            current.result = sanitize_json_for_postgres({**result, "reconciliation_refund_pending": True})
            current.save(update_fields=["result", "updated_at"])
            run.result, run.run_request = current.result, current.run_request

        charged_user = None
        charged_user_id = stash.get("charged_user_id")
        if charged_user_id:
            from django.contrib.auth import get_user_model

            charged_user = get_user_model().objects.filter(pk=charged_user_id).first()
        if charged_user is None:
            logger.warning(
                "content_factory_dispatch_deferred_refund_skipped run_id=%s reason=charged_user_missing",
                run.run_id,
            )
            return
        refund_kwargs = {
            "charged_user": charged_user,
            "actor_id": str(stash.get("actor_id") or ""),
            "article_request": stash.get("article_request") or {},
            "domain": current.domain,
            "reason": stash.get("reason") or "Content Factory queue did not start.",
        }
        if stash.get("kind") == CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION:
            _refund_roo_points_for_content_island_topic_start(**refund_kwargs)
        else:
            _refund_roo_points_for_article_start(**refund_kwargs)
        # Refund I/O runs without a run lock. Retain any newer worker receipt,
        # terminal state and payer/requester history when settling its flags.
        with transaction.atomic():
            current = ContentFactoryRun.objects.select_for_update().filter(pk=run.pk).first()
            if current is None:
                return
            current.result = sanitize_json_for_postgres({**(current.result or {}),
                "dispatch_refund_processed": True, "reconciliation_refund_pending": False})
            current.run_request = {**(current.run_request or {}), "roo_points_billing_status": "refunded"}
            current.save(update_fields=["result", "run_request", "updated_at"])
            run.result, run.run_request = current.result, current.run_request
    except Exception:
        logger.warning("content_factory_dispatch_deferred_refund_pending run_id=%s", run.run_id)
        return
    logger.warning("content_factory_dispatch_deferred_refund_processed run_id=%s client_request_id=%s",
                   run.run_id, run_request.get("client_request_id"))


def _fail_unconfirmed_dispatch_run(run, *, outcome, lookup_payload=None):
    """Fail only a confirmed no-work dispatch and release its withheld refund."""
    from content_factory.dispatch_outbox import dispatch_failure_details, safe_text
    if run.status == "cancelled":
        # It was stopped, so it didn't fail. That its order went nowhere only means that nobody has to be told.
        # What was recorded about the stop decides on its points (_settle_sweep_refunds).
        if "article_terminal_refund" not in (run.result or {}):
            _process_pending_dispatch_refund(run)
        return run
    run_request = dict(run.run_request) if isinstance(run.run_request, dict) else {}
    lookup_payload = lookup_payload or {}
    code, detail = dispatch_failure_details(outcome, lookup_payload)
    result = dict(run.result) if isinstance(run.result, dict) else {}
    result.update(
        {
            "dispatch_confirmed_absent": outcome == "not_received",
            "dispatch_outcome": outcome,
            "error_code": code,
            "error": detail,
            "errors": [detail],
            "message": detail,
            "retryable": True,
            "reconciliation_refund_pending": bool(run_request.get("pending_billing_refund") and not result.get("dispatch_refund_processed")),
        }
    )
    if outcome == "rejected":
        result["backend_code"] = safe_text(str(lookup_payload.get("error") or "").removeprefix("backend_rejected:"), 100)
    run_request["dispatch_pending_resolution"] = False
    run.status = ContentFactoryRunStatus.FAILED
    run.error = detail
    run.result = sanitize_json_for_postgres(result)
    run.run_request = sanitize_json_for_postgres(run_request)
    run.save(update_fields=["status", "error", "result", "run_request", "updated_at"])
    logger.warning(
        "content_factory_dispatch_no_work run_id=%s workflow=%s outcome=%s",
        run.run_id,
        run.workflow,
        outcome,
    )
    _process_pending_dispatch_refund(run)
    return run


def _resolve_dispatch_token_run(run):
    """Poll-time resolution for a provisional token-keyed run.

    Returns the (possibly re-keyed) run when something changed, else None:
    - key lookup says started → bind the local record to the real run_id;
    - confirmed no work AND the run has aged past the grace window (covers an
      overloaded content-factory processing the timed-out POST late) → fail
      honestly + release the withheld refund;
    - anything else → stay pending; the next poll retries.
    """
    remote_config = _content_factory_remote_config()
    if not remote_config["enabled"]:
        return None
    token = str(run.run_id or "").strip()
    outcome, lookup_payload = _lookup_content_factory_dispatch_by_key(remote_config, token)
    if outcome == "started":
        bound = bind_dispatch_token_run(
            client_request_id=token,
            remote_run_id=lookup_payload.get("run_id"),
        )
        return bound
    if outcome == "rejected":
        return _fail_unconfirmed_dispatch_run(run, outcome=outcome, lookup_payload=lookup_payload)
    if (run.run_request or {}).get("dispatch_outbox_reserved"):
        from content_factory.dispatch_models import ContentFactoryDispatchOutbox
        row = ContentFactoryDispatchOutbox.objects.filter(client_request_id=token).first()
        if row and row.state in {"pending", "delivering", "refund_pending", "awaiting_resolution"}:
            return None
    if outcome in {"not_received", "received_not_started"}:
        age_seconds = (timezone.now() - run.created_at).total_seconds()
        if age_seconds < CONTENT_FACTORY_DISPATCH_ABSENT_GRACE_SECONDS:
            return None
        return _fail_unconfirmed_dispatch_run(run, outcome=outcome, lookup_payload=lookup_payload)
    return None


def _queue_content_factory_run(*, endpoint, workflow, context, config, payload, billing_refund_context=None):
    from content_factory.service_capabilities import require_writable
    require_writable()
    require_unlocked_remote_call()
    if endpoint in ("article", "discovery") and "accepted_profile" not in payload:
        from .website_research import dispatch_snapshot
        payload.update(dispatch_snapshot(context.organization, config))
    from .p2_foundation import stamp_run_request
    stamp_run_request(payload, organization=context.organization)
    # Freeze the address before dispatch. This is local provenance only and
    # must not change the worker request or its billing/deduplication key.
    scope = None
    if workflow in ("auto_discovery", "website_baseline"):
        from founder_tools.website_address import site_scope
        scope = site_scope(config)
    actor_id = founder_actor_id_for_user(context.profile.user)
    remote_config = _content_factory_remote_config()
    remote_data = {}
    remote_run_id = ""
    # Every dispatch carries an idempotency key (article/content-island charges
    # already minted one; mint for the rest). The SAME key is reused across
    # in-call retries so content-factory can dedupe, and it doubles as the
    # provisional local run id when the outcome stays ambiguous.
    dispatch_key = str(payload.get("client_request_id") or "").strip()
    if not dispatch_key:
        dispatch_key = _mint_dispatch_client_request_id(workflow)
        payload["client_request_id"] = dispatch_key
    dispatch_unresolved = False
    confirmed_dispatch_outcome = None
    portable_reservation = None
    editorial_rejection = None
    if not remote_config["enabled"]:
        technical_error = _content_factory_unavailable_message(remote_config)
        logger.warning(
            "content_factory_dispatch_blocked workflow=%s endpoint=%s reason=%s url_configured=%s api_key_configured=%s is_local_env=%s",
            workflow,
            endpoint,
            technical_error,
            bool(remote_config["base_url"]),
            bool(remote_config["api_key_configured"]),
            bool(remote_config["is_local_env"]),
        )
        remote_data = _blocked_worker_payload(
            workflow=workflow,
            technical_error=technical_error,
            diagnostics=_content_factory_diagnostics(remote_config, workflow=workflow, endpoint=endpoint),
            retryable=True,
        )
    else:
        url = f"{remote_config['base_url']}/api/runs/{endpoint}"
        logger.info(
            "content_factory_dispatch_start workflow=%s endpoint=%s url_configured=%s api_key_configured=%s client_request_id=%s",
            workflow,
            endpoint,
            bool(remote_config["base_url"]),
            bool(remote_config["api_key_configured"]),
            dispatch_key,
        )
        response = None
        request_exception = None
        recovered_by_key = None
        post_attempted = False
        for attempt in range(1, CONTENT_FACTORY_DISPATCH_MAX_POST_ATTEMPTS + 1):
            if endpoint == "article":
                editorial_rejection = _refresh_article_editorial_payload(organization=context.organization, payload=payload)
                if editorial_rejection is not None:
                    break
                portable_reservation = reserve_portable_dispatch_intent(
                    organization=context.organization, workflow=workflow, actor_id=actor_id, payload=payload)
            from .research_workspace import RESEARCH_WORKFLOWS, ResearchWorkspaceConflict, require_research_admission, research_config, reset_state
            if workflow in RESEARCH_WORKFLOWS and reset_state(config):
                try:
                    require_research_admission(research_config(context.organization), context.organization, dispatch_key)
                except ResearchWorkspaceConflict as exc:
                    # Reuse dispatch lookup/refund handling for a request that
                    # lost permission to start after its original preflight.
                    editorial_rejection = Response({"detail": str(exc)}, status=409)
                    break
            try:
                post_attempted = True
                from content_factory.run_queue_position import with_interactive_queue_class
                response = http_client.post(url, json=with_interactive_queue_class(payload), headers=_content_factory_headers(), timeout=(3, 10))
                request_exception = None
            except http_client.RequestException as exc:
                request_exception = exc
                response = None
            if response is not None and response.status_code < 500:
                break
            logger.warning(
                "content_factory_dispatch_transient_failure workflow=%s endpoint=%s attempt=%s/%s status_code=%s error=%s",
                workflow,
                endpoint,
                attempt,
                CONTENT_FACTORY_DISPATCH_MAX_POST_ATTEMPTS,
                getattr(response, "status_code", None),
                request_exception,
            )
            # cf#670 retry discipline: before re-POSTing (and after the final
            # attempt), check whether the failed POST actually landed — a lost
            # RESPONSE is not a lost dispatch. Re-POSTing with the same key is
            # safe either way: content-factory claims the key before enqueueing
            # and replays the existing run.
            outcome, lookup_payload = _lookup_content_factory_dispatch_by_key(remote_config, dispatch_key)
            if outcome == "started":
                recovered_by_key = lookup_payload
                break

        if editorial_rejection is not None and not post_attempted and billing_refund_context:
            # A caller may repeat a previously charged idempotency key. No POST
            # in *this* call does not prove that key has never reached a worker.
            outcome, lookup_payload = _lookup_content_factory_dispatch_by_key(remote_config, dispatch_key)
            if outcome == "started":
                recovered_by_key = lookup_payload
            else:
                # Even an immediate absent lookup can race an earlier in-flight
                # call. Retain the established grace/lookup refund discipline.
                dispatch_unresolved = True

        from .research_http_commands import receipt_matches
        if recovered_by_key is not None and not receipt_matches(
                context.organization, endpoint, workflow, payload, recovered_by_key):
            recovered_by_key = None
            dispatch_unresolved = True
        if editorial_rejection is not None and recovered_by_key is None:
            remote_data = _blocked_worker_payload(
                workflow=workflow,
                detail=str(editorial_rejection.data["detail"]),
                status_code=editorial_rejection.status_code,
                response_payload=editorial_rejection.data,
                retryable=False,
            )
            # Policy may change after a lost response/5xx. Stop new POSTs, but
            # keep the original key/outcome pending: that request may have been
            # accepted. Existing lookup/grace handling decides any later refund.
            dispatch_unresolved = dispatch_unresolved or post_attempted
        elif recovered_by_key is not None:
            remote_run_id = str(recovered_by_key.get("run_id") or "").strip()
            remote_data = {
                "run_id": remote_run_id,
                "status": recovered_by_key.get("run_status") or recovered_by_key.get("status") or "queued",
                "client_request_id": dispatch_key,
                "dispatch_recovered_by_key": True,
            }
            if editorial_rejection is not None:
                # Acknowledging an existing run is not new generation approval.
                remote_data["diagnostics"] = {"editorial_policy_recheck": dict(editorial_rejection.data)}
            logger.warning(
                "content_factory_dispatch_recovered_via_key workflow=%s endpoint=%s run_id=%s client_request_id=%s",
                workflow,
                endpoint,
                remote_run_id,
                dispatch_key,
            )
        elif response is not None and response.status_code in (200, 202):
            try:
                accepted_payload = response.json() if response.content else {}
            except (TypeError, ValueError):
                accepted_payload = {}
            remote_data = accepted_payload if isinstance(accepted_payload, dict) else {}
            if not receipt_matches(context.organization, endpoint, workflow, payload, remote_data):
                remote_data = {}
            run_id = str(remote_data.get("run_id") or remote_data.get("job_id") or remote_data.get("task_id") or "").strip()
            remote_run_id = run_id
            logger.info(
                "content_factory_dispatch_result workflow=%s endpoint=%s status_code=%s run_id=%s idempotent=%s",
                workflow,
                endpoint,
                response.status_code,
                run_id,
                bool(remote_data.get("idempotent")),
            )
            if not run_id:
                # An accepted response without its identity is still an uncertain
                # dispatch. Resolve the original key; never manufacture a child
                # or treat a missing field as proof that no work was accepted.
                outcome, lookup_payload = _lookup_content_factory_dispatch_by_key(remote_config, dispatch_key)
                expected_receipt = {"client_request_id": dispatch_key, "domain": context.organization.domain,
                    "workflow": workflow, "endpoint": endpoint}
                if (not receipt_matches(context.organization, endpoint, workflow, payload, lookup_payload)
                        or any(lookup_payload.get(field) is not None and lookup_payload[field] != expected
                               for field, expected in expected_receipt.items())):
                    outcome = "unknown"
                if outcome == "started":
                    observed_id = str(lookup_payload["run_id"]).strip()
                    provisional = ContentFactoryRun.objects.filter(run_id=dispatch_key).first()
                    observed = ContentFactoryRun.objects.filter(run_id=observed_id).first()
                    local_rows = [row for row in (provisional, observed) if row is not None]
                    if any((row.organization_id is not None and row.organization_id != context.organization.pk)
                            or (row.domain and row.domain != context.organization.domain)
                            or (row.workflow and row.workflow != workflow)
                            or (isinstance(row.run_request, dict) and row.run_request.get("client_request_id")
                                and row.run_request["client_request_id"] != dispatch_key) for row in local_rows):
                        outcome = "unknown"
                    else:
                        bound = bind_dispatch_token_run(client_request_id=dispatch_key, remote_run_id=observed_id)
                        if provisional is not None and observed_id != dispatch_key and bound is None:
                            # A concurrent authenticated callback can win the bind.
                            bound = ContentFactoryRun.objects.filter(run_id=observed_id,
                                organization=context.organization, domain=context.organization.domain,
                                workflow=workflow, run_request__client_request_id=dispatch_key).first()
                            if bound is None:
                                outcome = "unknown"
                        if outcome == "started":
                            acknowledged = bound or observed
                            if acknowledged is not None:
                                with transaction.atomic():
                                    acknowledged = ContentFactoryRun.objects.select_for_update().get(pk=acknowledged.pk)
                                    request = dict(acknowledged.run_request or {})
                                    if request.get("client_request_id") == dispatch_key:
                                        request.pop("dispatch_pending_resolution", None)
                                        ContentFactoryRun.objects.filter(pk=acknowledged.pk).update(run_request=request)
                if outcome == "started":
                    remote_run_id = str(lookup_payload["run_id"]).strip()
                    remote_data = {"run_id": remote_run_id,
                        "status": lookup_payload.get("run_status") or lookup_payload.get("status") or "queued",
                        "client_request_id": dispatch_key, "dispatch_recovered_by_key": True}
                    payload.pop("dispatch_pending_resolution", None)
                else:
                    remote_data = _blocked_worker_payload(
                        workflow=workflow,
                        detail="Content Factory did not return a run id.",
                        technical_error="Content Factory queue response did not include run_id, job_id, or task_id.",
                        status_code=response.status_code,
                        response_payload=remote_data,
                        diagnostics=_content_factory_diagnostics(remote_config, workflow=workflow, endpoint=endpoint),
                        retryable=True,
                    )
                    if outcome in {"received_not_started", "rejected"}:
                        # Keep legacy receipt vocabulary in its existing audited
                        # writer, after the ordinary local/refund transaction.
                        confirmed_dispatch_outcome = (outcome, lookup_payload)
                        payload["dispatch_pending_resolution"] = False
                    else:
                        # Immediate absence can race an in-flight accepted POST;
                        # the existing keyed grace resolver owns later no-work proof.
                        dispatch_unresolved = True
        elif response is not None:
            try:
                response_payload = response.json()
            except Exception:
                response_payload = {}
            detail = (
                response_payload.get("detail")
                or response_payload.get("error")
                or response_payload.get("message")
                or response.text
                or f"Content Factory returned {response.status_code}."
            )
            rejection = detail if isinstance(detail, dict) else response_payload
            explicitly_rejected = isinstance(rejection, dict) and rejection.get("code") == "dispatch_rejected"
            if explicitly_rejected:
                detail = "The article start was rejected before it entered the queue. Any charged points have been refunded. Try again."
            logger.warning(
                "content_factory_dispatch_blocked workflow=%s endpoint=%s status_code=%s",
                workflow,
                endpoint,
                response.status_code,
            )
            remote_data = _blocked_worker_payload(
                workflow=workflow,
                detail=str(detail),
                technical_error=str(detail),
                status_code=response.status_code,
                response_payload=response_payload,
                diagnostics=_content_factory_diagnostics(remote_config, workflow=workflow, endpoint=endpoint),
                retryable=response.status_code >= 500,
            )
            if explicitly_rejected:
                remote_data.update(status="failed", error_code="dispatch_rejected", backend_code=rejection.get("backend_code"), retryable=True)
            else:
                # The refusal's own code is the run's code, so the registry,
                # the journey and self-heal can map it (INSUFFICIENT_ROO_POINTS
                # becomes the buy-points ask instead of an unexplained block).
                refusal_code = content_factory_refusal_code(response_payload)
                if refusal_code:
                    remote_data["error_code"] = refusal_code
                # A later generic HTTP refusal can follow an earlier accepted POST.
                # Only the keyed rejection receipt proves no run owns this identity.
                dispatch_unresolved = True
        else:
            logger.warning(
                "content_factory_dispatch_blocked workflow=%s endpoint=%s reason=request_exception error=%s",
                workflow,
                endpoint,
                request_exception,
            )
            remote_data = _blocked_worker_payload(
                workflow=workflow,
                technical_error=str(request_exception),
                diagnostics=_content_factory_diagnostics(remote_config, workflow=workflow, endpoint=endpoint),
                retryable=True,
            )
            # The POST may have been processed after our read timeout; the
            # run is provisional until the key lookup proves it either way.
            dispatch_unresolved = True

    if payload.get("dispatch_outbox_reserved"):
        from content_factory.dispatch_outbox import mark_dispatch_delivered
        from content_factory.dispatch_models import ContentFactoryDispatchOutbox
        if remote_run_id:
            mark_dispatch_delivered(dispatch_key, remote_run_id)
        elif remote_data.get("error_code") == "dispatch_rejected":
            ContentFactoryDispatchOutbox.objects.filter(client_request_id=dispatch_key, state__in=["pending", "delivering"]).update(
                state="refund_pending", last_error=remote_data.get("error_code") or "dispatch_rejected", updated_at=timezone.now())
        else:
            dispatch_unresolved = True
            if editorial_rejection is None:
                subject = "research" if endpoint == "discovery" else "article"
                remote_data = {"status": "queued", "message": f"Starting your {subject}. Delivery will retry automatically.",
                               "client_request_id": dispatch_key, "retryable": True}

    with transaction.atomic() if portable_reservation is not None else nullcontext():
        if portable_reservation is not None:
            # A first mirror may have bound the original row while the queue reply
            # was in flight (or lost). Its identity is stronger than transport doubt.
            portable_reservation = ContentFactoryRun.objects.select_for_update().get(pk=portable_reservation.pk)
            if portable_reservation.run_id != dispatch_key:
                remote_run_id = portable_reservation.run_id
                dispatch_unresolved = False
                # Keep the callback's progress, result and failure diagnostics.
                remote_data = {}

        if billing_refund_context and not remote_run_id:
            if dispatch_unresolved:
                # The dispatch may have landed (lost response). Refunding now while
                # the real run starts is the refund-then-ghost bug: withhold the
                # refund and stash what the deferred refund needs; the poll path
                # releases it once the key lookup confirms the dispatch is absent.
                payload["pending_billing_refund"] = {
                    "kind": str(billing_refund_context.get("kind") or ""),
                    "charged_user_id": getattr(billing_refund_context.get("charged_user"), "pk", None),
                    "actor_id": actor_id,
                    "reason": billing_refund_context.get("reason") or "Content Factory queue did not start.",
                    "article_request": {
                        "client_request_id": dispatch_key,
                        "domain": context.organization.domain,
                        "requested_topic_count": payload.get("requested_topic_count", 4),
                        "topic": str(payload.get("topic") or payload.get("custom_title") or payload.get("target_keyword") or ""),
                    },
                }
                logger.warning(
                    "content_factory_dispatch_refund_withheld workflow=%s endpoint=%s client_request_id=%s "
                    "reason=dispatch_outcome_ambiguous",
                    workflow,
                    endpoint,
                    dispatch_key,
                )
            else:
                refund_kwargs = {
                    "charged_user": billing_refund_context.get("charged_user"),
                    "actor_id": actor_id,
                    "article_request": billing_refund_context.get("article_request") or {},
                    "domain": context.organization.domain,
                    "reason": billing_refund_context.get("reason") or "Content Factory queue did not start.",
                }
                if billing_refund_context.get("kind") == CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION:
                    _refund_roo_points_for_content_island_topic_start(**refund_kwargs)
                else:
                    _refund_roo_points_for_article_start(**refund_kwargs)
                if payload.get("dispatch_outbox_reserved"):
                    ContentFactoryDispatchOutbox.objects.filter(client_request_id=dispatch_key, state="refund_pending").update(
                        state="failed", updated_at=timezone.now())

        if dispatch_unresolved:
            # Marks the provisional run for poll-time resolution (bind to the real
            # run, or fail honestly + refund once confirmed absent after a grace
            # window). Local-only: the POST already happened.
            payload["dispatch_pending_resolution"] = True

        if portable_reservation is not None and portable_reservation.run_id == dispatch_key:
            from .portable_drafts import PORTABLE_DISPATCH_RESERVATION
            # Keep deferred billing and transport resolution on the reserved row.
            portable_reservation.run_request = {**portable_reservation.run_request, **payload}
            if not dispatch_unresolved and not remote_run_id:
                portable_reservation.run_request.pop(PORTABLE_DISPATCH_RESERVATION, None)
                portable_reservation.run_request.pop("dispatch_pending_resolution", None)
            portable_reservation.save(update_fields=["run_request", "updated_at"])

        if remote_run_id and portable_reservation is not None:
            bind_portable_dispatch_snapshot(remote_run_id=remote_run_id,
                payload={"domain": context.organization.domain, "workflow": workflow,
                         "run_id": remote_run_id, "run_request": payload})
        run = _create_local_run(
            workflow=workflow,
            domain=context.organization.domain,
            github_repo="" if payload.get("delivery_mode") == "content_only" else config.github_repo or payload.get("github_repo") or "",
            actor_id=actor_id,
            payload={**payload, "startup_website_scope": scope} if scope else payload,
            remote_data=remote_data,
            fallback_run_id=remote_run_id or dispatch_key,
            **({"intake_org": context.organization} if workflow == "startup_autofill" and payload.get("intake_lookup_id") else {}),
        )
        if remote_run_id and run.status == "cancelled" and billing_refund_context:
            # The run was stopped before the worker took it. Its cancelled history
            # survives; settle only the same recorded payer's debit, with durable
            # refund retries.
            if payload.get("dispatch_outbox_reserved"):
                ContentFactoryDispatchOutbox.objects.filter(client_request_id=dispatch_key,
                    state__in=["pending", "delivering", "delivered"]).update(state="refund_pending",
                        run_id=remote_run_id, last_error="run_cancelled", updated_at=timezone.now())
            try:
                refund = _refund_roo_points_for_content_island_topic_start if billing_refund_context.get("kind") == CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION else _refund_roo_points_for_article_start
                refund(charged_user=billing_refund_context.get("charged_user"), actor_id=actor_id,
                    article_request=billing_refund_context.get("article_request") or {},
                    domain=context.organization.domain, reason="The run was stopped before it began.")
                if payload.get("dispatch_outbox_reserved"):
                    ContentFactoryDispatchOutbox.objects.filter(client_request_id=dispatch_key,
                        state="refund_pending").update(state="failed", updated_at=timezone.now())
            except Exception:
                run.result = {**(run.result or {}), "reconciliation_refund_pending": True}
                run.save(update_fields=["result", "updated_at"])
                logger.warning("content_factory_late_dispatch_refund_pending run_id=%s", run.run_id)
    if confirmed_dispatch_outcome is not None:
        outcome, lookup_payload = confirmed_dispatch_outcome
        return _fail_unconfirmed_dispatch_run(run, outcome=outcome, lookup_payload=lookup_payload)
    return run


def _run_start_payload(run):
    result = run.result if isinstance(run.result, dict) else {}
    error = str(run.error or result.get("error") or result.get("message") or "").strip()
    raw_errors = result.get("errors")
    errors = [str(item) for item in raw_errors if item] if isinstance(raw_errors, list) else []
    if error and error not in errors:
        errors.insert(0, error)
    payload = {
        "run_id": run.run_id,
        "runId": run.run_id,
        "status": run.status,
    }
    if error:
        payload["error"] = error
    if errors:
        payload["errors"] = errors
    if result.get("retryable") is not None:
        payload["retryable"] = bool(result.get("retryable"))
    if isinstance(result.get("diagnostics"), dict):
        payload["diagnostics"] = result["diagnostics"]
    return public_run_payload(payload)


def _autofill_start_payload(run):
    result = run.result if isinstance(run.result, dict) else {}
    error = str(run.error or result.get("error") or result.get("message") or "").strip()
    raw_errors = result.get("errors")
    errors = [str(item) for item in raw_errors if item] if isinstance(raw_errors, list) else []
    if error and error not in errors:
        errors.insert(0, error)
    return public_run_payload({
        "run_id": run.run_id,
        "runId": run.run_id,
        "status": run.status,
        "error": error,
        "errors": errors,
        "costPoints": 0,
        "charged": False,
    })


def _autofill_start_response(run, *, reused_active_run=False, research_company_id=None):
    payload = _autofill_start_payload(run)
    saved_request = run.run_request if isinstance(getattr(run, "run_request", None), dict) else {}
    company_id = str(research_company_id or saved_request.get("company_id") or "").strip()
    if company_id:
        payload["companyId"] = company_id
        payload["researchCompanyId"] = company_id
    logger.info(
        "vibe_marketing_autofill_start_response run_id=%s domain=%s workflow=%s status=%s reused_active_run=%s has_error=%s",
        run.run_id,
        run.domain,
        run.workflow,
        run.status,
        bool(reused_active_run),
        bool(payload["error"] or payload["errors"]),
    )
    return Response(payload, status=status.HTTP_202_ACCEPTED)


def _call_content_factory_run_action(*, run_id, action, payload, workflow="article_generation", timeout=(3, 15),
                                     transport_errors_are_pending=False):
    """Ask the writer to stop one of its runs, or to try one again. What went wrong comes back as words."""
    from content_factory.service_capabilities import require_writable
    require_writable()
    require_unlocked_remote_call()
    payload = dict(payload or {})
    remote_config = _content_factory_remote_config()
    if not remote_config["enabled"]:
        technical_error = _content_factory_unavailable_message(remote_config)
        logger.warning(
            "content_factory_action_blocked run_id=%s workflow=%s action=%s reason=%s",
            run_id,
            workflow,
            action,
            technical_error,
        )
        return _blocked_worker_payload(
            workflow=workflow,
            technical_error=technical_error,
            diagnostics=_content_factory_diagnostics(remote_config, run_id=run_id, workflow=workflow, action=action),
            retryable=True,
        )

    from . import founder_library_commands
    founder_library_commands.before_transport(run_id=run_id, action=action)
    try:
        response = http_client.post(
            f"{remote_config['base_url']}/api/runs/{run_id}/{action}",
            json=payload,
            headers=_content_factory_headers(),
            timeout=timeout,
        )
    except http_client.RequestException as exc:
        if transport_errors_are_pending:
            return {
                "status": "action_pending",
                "action": action,
                "error": str(exc),
                "errors": [str(exc)],
                "content_factory_transport_error": True,
                "retryable": True,
                "diagnostics": _content_factory_diagnostics(
                    remote_config,
                    run_id=run_id,
                    workflow=workflow,
                    action=action,
                ),
            }
        return _blocked_worker_payload(
            workflow=workflow,
            technical_error=str(exc),
            diagnostics=_content_factory_diagnostics(remote_config, run_id=run_id, workflow=workflow, action=action),
            retryable=True,
        )

    if response.status_code in (200, 202):
        return response.json() if response.content else {}

    try:
        response_payload = response.json()
    except Exception:
        response_payload = {}
    raw_detail = response_payload.get("detail") or response_payload.get("error") or response.text
    detail = (
        raw_detail.get("message") or raw_detail.get("detail") or raw_detail.get("error")
        if isinstance(raw_detail, dict)
        else raw_detail
    )
    return {
        "error": str(detail or f"Content Factory returned {response.status_code}."),
        "errors": [str(detail or f"Content Factory returned {response.status_code}.")],
        "content_factory_status_code": response.status_code,
        "content_factory_response": response_payload,
        "retryable": response.status_code >= 500,
    }


def _lookup_query(request) -> str:
    return str(request.query_params.get("q") or request.query_params.get("query") or "").strip()


def _lookup_requires_founder(request):
    profile = get_or_create_founder_profile(request.user)
    if profile.role != profile.ROLE_FOUNDER:
        return Response({"detail": "Only founders can access Vibe Marketing."}, status=status.HTTP_403_FORBIDDEN)
    return None


def _google_place_prediction_to_suggestion(prediction):
    if not isinstance(prediction, dict):
        return None
    place_id = str(prediction.get("placeId") or prediction.get("place") or "").strip()
    text = prediction.get("text") if isinstance(prediction.get("text"), dict) else {}
    structured = prediction.get("structuredFormat") if isinstance(prediction.get("structuredFormat"), dict) else {}
    main_text = structured.get("mainText") if isinstance(structured.get("mainText"), dict) else {}
    secondary_text = structured.get("secondaryText") if isinstance(structured.get("secondaryText"), dict) else {}
    label = str(text.get("text") or "").strip()
    city = str(main_text.get("text") or "").strip()
    secondary = str(secondary_text.get("text") or "").strip()
    if not label:
        label = ", ".join(part for part in [city, secondary] if part)
    if not label:
        return None
    parts = [part.strip() for part in label.split(",") if part.strip()]
    if not city and parts:
        city = parts[0]
    return {
        "id": place_id or label,
        "label": label,
        "city": city,
        "region": parts[-2] if len(parts) > 2 else "",
        "country": parts[-1] if len(parts) > 1 else "",
        "placeId": place_id,
    }


class VibeMarketingLocationLookupView(APIView):
    def get(self, request):
        error_response = _lookup_requires_founder(request)
        if error_response:
            return error_response

        query = _lookup_query(request)
        api_key = getattr(settings, "GOOGLE_PLACES_API_KEY", "")
        if len(query) < 3:
            return Response({"configured": bool(api_key), "suggestions": []}, status=status.HTTP_200_OK)
        if not api_key:
            return Response({"configured": False, "suggestions": []}, status=status.HTTP_200_OK)

        payload = {
            "input": query,
            "includedPrimaryTypes": ["(cities)"],
            "languageCode": "en",
            "regionCode": "au",
        }
        session_token = str(request.query_params.get("sessionToken") or request.query_params.get("session_token") or "").strip()
        if session_token:
            payload["sessionToken"] = session_token

        try:
            response = http_client.post(
                "https://places.googleapis.com/v1/places:autocomplete",
                json=payload,
                headers={
                    "Content-Type": "application/json",
                    "X-Goog-Api-Key": api_key,
                    "X-Goog-FieldMask": ",".join(
                        [
                            "suggestions.placePrediction.place",
                            "suggestions.placePrediction.placeId",
                            "suggestions.placePrediction.text.text",
                            "suggestions.placePrediction.structuredFormat.mainText.text",
                            "suggestions.placePrediction.structuredFormat.secondaryText.text",
                        ]
                    ),
                },
                timeout=(2, 5),
            )
            if getattr(response, "status_code", 200) >= 400:
                raise http_client.RequestException(f"Google Places returned {response.status_code}.")
            data = response.json()
        except Exception:
            return Response({"configured": True, "suggestions": [], "error": "Location lookup is unavailable."}, status=status.HTTP_200_OK)

        suggestions = []
        for item in data.get("suggestions", []) if isinstance(data, dict) else []:
            prediction = item.get("placePrediction") if isinstance(item, dict) else None
            suggestion = _google_place_prediction_to_suggestion(prediction)
            if suggestion:
                suggestions.append(suggestion)
        return Response({"configured": True, "suggestions": suggestions[:5]}, status=status.HTTP_200_OK)


def _local_xml_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xml_text(element, *names: str) -> str:
    wanted = set(names)
    for node in element.iter():
        # Skip whitespace-only text: in pretty-printed ABR responses a wrapper element
        # (e.g. <ABN>) whose name is in ``names`` carries only indentation, so we must
        # keep looking for the real leaf value (e.g. <identifierValue>) inside it.
        if _local_xml_name(node.tag) in wanted and node.text and node.text.strip():
            return node.text.strip()
    return ""


def _format_abn(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11:
        return f"{digits[:2]} {digits[2:5]} {digits[5:8]} {digits[8:]}"
    return value.strip()


def _abn_records_from_xml(xml_text: str) -> list[dict]:
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return []

    candidates = [
        node
        for node in root.iter()
        if _local_xml_name(node.tag)
        in {"searchResultsRecord", "businessEntity", "businessEntity200506", "businessEntity201205", "businessEntity201408", "businessEntity202001"}
    ]
    if not candidates:
        candidates = [root]

    results = []
    seen = set()
    for node in candidates:
        abn = _format_abn(_xml_text(node, "identifierValue", "ABN", "abn"))
        if not abn or abn in seen:
            continue
        seen.add(abn)
        # ASICNumber can be an ACN or another ASIC registration number. Entity type
        # determines whether company-specific ACN checks apply downstream.
        acn = format_acn(_xml_text(node, "ASICNumber", "ACN", "acn"))
        results.append(
            {
                "abn": abn,
                "acn": acn or None,
                "entityName": _xml_text(node, "organisationName", "entityName", "name"),
                "businessName": _xml_text(node, "businessName", "tradingName", "mainTradingName"),
                "names": list(dict.fromkeys(
                    value.text.strip()
                    for value in node.iter()
                    if _local_xml_name(value.tag) in {"organisationName", "entityName", "name"}
                    and value.text and value.text.strip()
                )),
                "status": _xml_text(node, "entityStatusCode", "status"),
                "entityTypeCode": _xml_text(node, "entityTypeCode"),
                "entityTypeName": _xml_text(node, "entityTypeName", "entityDescription", "entityTypeDescription"),
                "state": _xml_text(node, "stateCode", "state"),
                "postcode": _xml_text(node, "postcode"),
            }
        )
    return results


# ABR endpoint for an exact-ABN lookup. Shared by the type-ahead suggestion view and
# the registration-gate verification helper so they hit the same authoritative record.
ABR_SEARCH_BY_ABN_ENDPOINT = "https://abr.business.gov.au/abrxmlsearch/AbrXmlSearch.asmx/SearchByABNv202001"
ABR_SEARCH_BY_ACN_ENDPOINT = "https://abr.business.gov.au/abrxmlsearch/AbrXmlSearch.asmx/SearchByASICv201408"


def verify_company_with_abr(abn) -> dict:
    """Look an ABN or ACN up on the ABR and return authoritative entity status.

    Returns a structured dict the registration gate can act on without re-parsing XML::

        {
            "configured": bool,   # ABR auth GUID is set in settings
            "reachable": bool,    # the ABR request actually succeeded
            "found": bool,        # a record matched the ABN
            "abn": str | None,    # normalized 11 digits
            "acn": str | None,    # normalized 9 digits (ASICNumber), companies only
            "entity_type_code": str,
            "entity_type_name": str,
            "status": str,        # ABR entity status code, e.g. "Active"
            "active": bool,
            "is_company": bool,   # active Australian company (not required for perks)
            "names": list[str],   # legal and current trading/business names
        }

    Network/parse failures degrade to ``reachable=False`` rather than raising, so the
    caller decides whether to fail closed.
    """

    result = {
        "configured": False,
        "reachable": False,
        "found": False,
        "abn": normalize_abn(abn),
        "acn": None,
        "entity_type_code": "",
        "entity_type_name": "",
        "status": "",
        "active": False,
        "is_company": False,
        "names": [],
    }

    lookup_acn = normalize_acn(abn) if not result["abn"] else None
    if not result["abn"] and not lookup_acn:
        return result

    auth_guid = getattr(settings, "ABR_LOOKUP_AUTHENTICATION_GUID", "")
    result["configured"] = bool(auth_guid)
    if not auth_guid:
        return result

    params = {
        "searchString": result["abn"] or lookup_acn,
        "includeHistoricalDetails": "N",
        "authenticationGuid": auth_guid,
    }
    try:
        endpoint = ABR_SEARCH_BY_ACN_ENDPOINT if lookup_acn else ABR_SEARCH_BY_ABN_ENDPOINT
        response = http_client.get(endpoint, params=params, timeout=(2, 6))
        if getattr(response, "status_code", 200) >= 400:
            raise http_client.RequestException(f"ABN Lookup returned {response.status_code}.")
        root = ElementTree.fromstring(response.text)
        if any(_local_xml_name(node.tag).lower() in {"exception", "exceptiondescription"} for node in root.iter()):
            return result
    except Exception:
        return result

    result["reachable"] = True
    records = _abn_records_from_xml(response.text)
    if not records:
        return result

    record = next((row for row in records if (
        normalize_acn(row.get("acn")) == lookup_acn
        and is_registered_company_entity_type(row.get("entityTypeCode"))
        if lookup_acn else normalize_abn(row.get("abn")) == result["abn"]
    )), None)
    if record is None:
        return result
    result["found"] = True
    result["abn"] = normalize_abn(record.get("abn"))
    result["acn"] = normalize_acn(record.get("acn"))
    result["entity_type_code"] = (record.get("entityTypeCode") or "").strip()
    if (is_registered_company_entity_type(result["entity_type_code"])
            and record.get("acn") and not validate_acn_checksum(record["acn"])):
        result["reachable"] = False
        result["found"] = False
        return result
    result["entity_type_name"] = (record.get("entityTypeName") or "").strip()
    result["names"] = record.get("names") or []
    result["status"] = (record.get("status") or "").strip()
    result["active"] = result["status"].lower() == "active"

    result["is_company"] = result["active"] and is_registered_company_entity_type(result["entity_type_code"])
    return result


class VibeMarketingAbnLookupView(APIView):
    def get(self, request):
        error_response = _lookup_requires_founder(request)
        if error_response:
            return error_response

        query = _lookup_query(request)
        auth_guid = getattr(settings, "ABR_LOOKUP_AUTHENTICATION_GUID", "")
        if len(query) < 3:
            return Response({"configured": bool(auth_guid), "suggestions": []}, status=status.HTTP_200_OK)
        if not auth_guid:
            return Response({"configured": False, "suggestions": []}, status=status.HTTP_200_OK)

        digits = re.sub(r"\D", "", query)
        is_numeric_lookup = bool(digits) and len(digits) >= 9 and re.fullmatch(r"[0-9\s-]+", query)
        if is_numeric_lookup:
            endpoint = ABR_SEARCH_BY_ACN_ENDPOINT if len(digits) == 9 else ABR_SEARCH_BY_ABN_ENDPOINT
            params = {"searchString": digits, "includeHistoricalDetails": "N", "authenticationGuid": auth_guid}
        else:
            endpoint = "https://abr.business.gov.au/abrxmlsearch/AbrXmlSearch.asmx/ABRSearchByNameAdvancedSimpleProtocol2017"
            params = {
                "name": query,
                "postcode": "",
                "legalName": "Y",
                "tradingName": "Y",
                "businessName": "Y",
                "activeABNsOnly": "Y",
                "NSW": "",
                "SA": "",
                "ACT": "",
                "VIC": "",
                "WA": "",
                "NT": "",
                "QLD": "",
                "TAS": "",
                "authenticationGuid": auth_guid,
                "searchWidth": "Typical",
                "minimumScore": "50",
                "maxSearchResults": "5",
            }

        try:
            response = http_client.get(endpoint, params=params, timeout=(2, 6))
            if getattr(response, "status_code", 200) >= 400:
                raise http_client.RequestException(f"ABN Lookup returned {response.status_code}.")
        except Exception:
            return Response({"configured": True, "suggestions": [], "error": "ABN lookup is unavailable."}, status=status.HTTP_200_OK)

        return Response({"configured": True, "suggestions": _abn_records_from_xml(response.text)[:5]}, status=status.HTTP_200_OK)


class VibeMarketingBootstrapView(APIView):
    def get(self, request):
        started_at = time.perf_counter()
        view = "full" if str(request.query_params.get("view") or "").strip().lower() == "full" else "summary"
        _profile, company, error_response = _resolve_profile_company_or_response(request)
        if error_response is not None:
            return error_response
        from core.middleware import add_server_timing
        step = time.perf_counter()
        # P1.6 (IF-P1-08): a startup with no website gets the same answer.
        context, error_response = _resolve_context_or_response(
            request, require_domain=bool(normalize_company_domain(company.domain)))
        if error_response:
            return error_response
        add_server_timing(request, "context", (time.perf_counter() - step) * 1000)
        step = time.perf_counter()
        payload = _serialize_bootstrap(context, request=request, view=view)
        add_server_timing(request, "serialize", (time.perf_counter() - step) * 1000)
        return _timed_vibe_response(payload, started_at=started_at, metric_name="vibe_bootstrap", view=view)


class VibeMarketingCompanyAvatarView(APIView):
    parser_classes = (MultiPartParser, FormParser)
    max_avatar_size_bytes = 10 * 1024 * 1024

    def _company(self, request):
        if not _company_id_from_request(request):
            return None, Response({"detail": "Choose a startup.", "field": "companyId"}, status=400)
        _profile, company, error = _resolve_profile_company_or_response(request)
        if error:
            return None, error
        from founder_tools.services import user_may_use_organization
        if company.organization_id and not user_may_use_organization(request.user, company.organization):
            return None, Response({"detail": "Only this startup's organization owner can change its shared logo."}, status=403)
        return company, None

    @staticmethod
    def _response(company):
        return Response({"company": {"id": str(company.id), "name": company.name,
                        "domain": company.domain, "avatarUrl": company.avatar_url or "",
                        "avatar_url": company.avatar_url or ""}}, status=200)

    def post(self, request):
        company, error = self._company(request)
        if error:
            return error
        avatar_file = request.FILES.get("avatar")
        if not avatar_file:
            return Response({"detail": "Upload a logo image."}, status=400)
        from founder_tools.logo_images import encode_company_logo
        try:
            output = encode_company_logo(avatar_file)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        except ImportError:
            logger.exception("Pillow is unavailable for company logo upload")
            return Response({"detail": "Logo upload is temporarily unavailable."}, status=503)
        try:
            from uuid import uuid4
            from core.firebase_utils import upload_file_to_storage
            destination = f"company-avatars/{company.id}/{uuid4().hex}.png"
            avatar_url = upload_file_to_storage(output, destination, content_type="image/png")
            if not avatar_url:
                raise ValueError("Storage returned no logo URL")
        except Exception:
            logger.exception("company_avatar_upload_failed company_id=%s user_id=%s", company.id, request.user.id)
            return Response({"detail": "Logo upload failed. Please try again."}, status=502)
        return self._save_branding(company, request.user, avatar_url)

    def _save_branding(self, company, user, avatar_url):
        from founder_tools.profile_fields import save_company_branding
        try:
            save_company_branding(company, user, avatar_url)
        except DatabaseError:
            logger.exception("company_avatar_save_failed company_id=%s user_id=%s", company.id, user.id)
            return Response({"detail": "The logo could not be saved. Please try again.",
                             "code": "company_logo_save_failed"}, status=503)
        return self._response(company)

    def delete(self, request):
        company, error = self._company(request)
        if error:
            return error
        return self._save_branding(company, request.user, "")


class VibeMarketingAuthorPhotoPreviewView(APIView):
    """Preview a pasted photo or store a scoped image upload for a Founder profile."""

    def post(self, request):
        from content_factory.author_photos import AuthorPhotoError, needs_copy, preview_photo

        if not _company_id_from_request(request):
            return Response({"detail": "Choose a startup.", "field": "companyId"}, status=400)
        _profile, company, error = _resolve_profile_company_or_response(request)
        if error:
            return error
        uploaded = getattr(request, "FILES", {}).get("photo")
        if uploaded is not None:
            from content_factory.author_photos import upload_photo
            from content_factory.models import AuthorPhoto
            try:
                url = upload_photo(uploaded, company_id=company.pk, organization_id=company.organization_id,
                                   user=request.user)
                record = AuthorPhoto.objects.filter(url=url).only("pk").first()
                return Response({"photoUrl": url, "photoId": str(record.pk) if record else ""}, status=200)
            except AuthorPhotoError as exc:
                return Response({"detail": str(exc), "code": exc.code}, status=exc.status)
        url = str(request.data.get("url") or "").strip()
        if len(url) > 2048 or not needs_copy(url):
            return Response({"detail": "Use a full https:// link to the photo.",
                             "code": "author_photo_invalid"}, status=400)
        try:
            return Response({"previewUrl": preview_photo(url)}, status=200)
        except AuthorPhotoError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status)


class VibeMarketingTopicFeedbackView(APIView):
    def get(self, request):
        context, error_response = _resolve_context_or_response(request, require_domain=True)
        if error_response:
            return error_response

        feedback_type = str(request.query_params.get("feedback_type") or "declined").strip() or "declined"
        include_restored = str(request.query_params.get("include_restored") or "").strip().lower() in {"1", "true", "yes"}
        try:
            limit = max(1, min(int(request.query_params.get("limit", 100)), 500))
        except (TypeError, ValueError):
            limit = 100
        try:
            offset = max(0, int(request.query_params.get("offset", 0)))
        except (TypeError, ValueError):
            offset = 0

        feedback = list_topic_feedback(
            context.organization,
            feedback_type=feedback_type,
            include_restored=include_restored,
            limit=limit,
            offset=offset,
        )
        return Response(
            {
                "domain": context.organization.domain,
                "count": len(feedback),
                "feedback": [serialize_topic_feedback(item) for item in feedback],
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        context, error_response = _resolve_context_or_response(request, require_domain=True)
        if error_response:
            return error_response

        from . import founder_library_commands as library
        if library.applies(request, context):
            return library.local(request=request, context=context, action="topic_feedback", resource="topics",
                invoke=lambda: self.post(request))

        keyword = str(request.data.get("keyword") or "").strip()
        if not keyword:
            return Response({"detail": "keyword is required"}, status=status.HTTP_400_BAD_REQUEST)

        from .research_workspace import accepts_research_write, research_config
        session_id = request.data.get("session_id") or request.data.get("sessionId") or None
        with transaction.atomic():
            Organization.objects.select_for_update().get(pk=context.organization.pk)
            if not accepts_research_write(research_config(context.organization), session_id):
                return Response(
                    {"detail": "This result belongs to a previous research workspace.", "retryable": False},
                    status=status.HTTP_409_CONFLICT,
                )
            feedback, created = record_topic_feedback(
                context.organization,
                keyword=keyword,
                feedback_type=str(request.data.get("feedback_type") or request.data.get("feedbackType") or "declined"),
                reason_code=str(request.data.get("reason_code") or request.data.get("reasonCode") or "not_appropriate"),
                reason_text=request.data.get("reason_text") or request.data.get("reasonText") or None,
                decline_scope=str(request.data.get("decline_scope") or request.data.get("declineScope") or "similar"),
                source=str(request.data.get("source") or "homepage_topic_card"),
                session_id=session_id,
            )
        return Response(
            {**serialize_topic_feedback(feedback), "created": created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class VibeMarketingTopicFeedbackRestoreView(APIView):
    def post(self, request, feedback_id):
        context, error_response = _resolve_context_or_response(request, require_domain=True)
        if error_response:
            return error_response

        from . import founder_library_commands as library
        if library.applies(request, context):
            return library.local(request=request, context=context, action="topic_restore", resource=feedback_id,
                invoke=lambda: self.post(request, feedback_id))

        try:
            feedback = TopicFeedback.objects.select_related("organization").get(
                pk=feedback_id,
                organization=context.organization,
            )
        except TopicFeedback.DoesNotExist:
            return Response({"detail": "Topic feedback not found."}, status=status.HTTP_404_NOT_FOUND)

        restored = restore_topic_feedback(feedback)
        return Response({**serialize_topic_feedback(restored), "restored": True}, status=status.HTTP_200_OK)


def _serialize_learned_rule(record):
    normalized = record.normalized_failure if isinstance(record.normalized_failure, dict) else {}
    distilled = normalized.get("distilled") if isinstance(normalized.get("distilled"), dict) else {}
    promoted = record.promoted_payload if isinstance(record.promoted_payload, dict) else {}
    hint = (
        promoted.get("article_component_feedback_hint")
        if isinstance(promoted.get("article_component_feedback_hint"), dict)
        else {}
    )
    return {
        "id": str(record.id),        # The web and the Mac app pass over a rule whose id is a number.
        "rule": str(distilled.get("rule") or hint.get("rule") or record.snippet_or_rule or "").strip(),
        "scope": _editorial_feedback_record_scope(record),
        "status": record.promotion_state,
        "componentId": str(normalized.get("component_id") or ""),
        "componentType": str(normalized.get("component_type") or ""),
        "componentLabel": str(normalized.get("component_label") or ""),
        "sourceComment": str(normalized.get("comment") or ""),
        "createdAt": record.created_at.isoformat() if record.created_at else None,
        "updatedAt": record.updated_at.isoformat() if record.updated_at else None,
    }


class VibeMarketingLearnedRulesView(APIView):
    """Rules the writer learned from this startup's comments on earlier articles. They shape
    every new article until the founder takes one back."""

    def get(self, request):
        context, error_response = _resolve_context_or_response(request, require_domain=True)
        if error_response:
            return error_response

        include_archived = str(request.query_params.get("include_archived") or "").strip().lower() in {"1", "true", "yes"}
        records = ContentFactoryHealingRecord.objects.filter(
            domain=normalize_company_domain(context.organization.domain),
            failure_kind="article_component_feedback",
        ).order_by("-updated_at")
        if not include_archived:
            records = records.exclude(promotion_state=ContentFactoryHealingPromotionState.ARCHIVED)
        return Response(
            {"rules": [_serialize_learned_rule(record) for record in records[:200]]},
            status=status.HTTP_200_OK,
        )


class VibeMarketingLearnedRuleDetailView(APIView):
    """Retract (archive) a learned rule so future articles stop applying it."""

    def delete(self, request, rule_id):
        context, error_response = _resolve_context_or_response(request, require_domain=True)
        if error_response:
            return error_response

        record = ContentFactoryHealingRecord.objects.filter(
            pk=rule_id,
            domain=normalize_company_domain(context.organization.domain),
            failure_kind="article_component_feedback",
        ).first()
        if not record:
            return Response({"detail": "Learned rule not found."}, status=status.HTTP_404_NOT_FOUND)

        promoted_payload = record.promoted_payload if isinstance(record.promoted_payload, dict) else {}
        record.promoted_payload = {**promoted_payload, "retracted_at": timezone.now().isoformat()}
        record.promotion_state = ContentFactoryHealingPromotionState.ARCHIVED
        record.save(update_fields=["promoted_payload", "promotion_state", "updated_at"])
        return Response({"rule": _serialize_learned_rule(record)}, status=status.HTTP_200_OK)


def _written_article_identity_keys_for_article(article):
    """Identity keys for ONE article, mirroring _written_article_identity_keys."""
    keys = {"slugs": set(), "keywords": set(), "analytics_ids": {str(getattr(article, "analytics_id", ""))}, "run_ids": {article.source_run_id} if article.source_run_id else set()}
    slug = slugify(str(article.slug or article.title or ""))
    title_slug = slugify(str(article.title or ""))
    keyword = _normalize_keyword_memory(article.primary_keyword)
    if slug:
        keys["slugs"].add(slug)
    if title_slug:
        keys["slugs"].add(title_slug)
    if keyword:
        keys["keywords"].add(keyword)
    return keys


def _written_article_lineage_members(article, organization):
    """Every non-cancelled article run belonging to the article's lineage(s).

    Seeds are runs matching source_run_id or the article's identity keys
    (slug, title-slug, normalized keyword); each seed expands through
    _article_draft_group_members. Multiple seeds cover regenerated topics
    with two lineages.
    """
    keys = _written_article_identity_keys_for_article(article)
    candidates = list(
        ContentFactoryRun.objects.filter(
            domain=organization.domain,
            workflow__in=ARTICLE_WORKFLOWS,
            run_request__saved_article=True,
            founder_article__isnull=True,
        ).exclude(status=ContentFactoryRunStatus.CANCELLED)
    )
    seeds = [
        run
        for run in candidates
        if (article.source_run_id and run.run_id == article.source_run_id)
        or _article_draft_matches_written(run, keys)
    ]
    members = {}
    for seed in seeds:
        for member in _article_draft_group_members(seed, organization):
            members[member.pk] = member
    return list(members.values())


class VibeMarketingWrittenArticleDiscardView(APIView):
    def post(self, request, article_id):
        context, error_response = _resolve_context_or_response(request, require_domain=True)
        if error_response:
            return error_response

        from . import founder_library_commands as library
        if library.applies(request, context):
            return library.external(request=request, context=context, action="discard", resource=article_id,
                invoke=lambda: self.post(request, article_id))

        article = current_articles(context.organization).filter(id=article_id).first()
        if article is None:
            # Also the double-click case: the first request deleted the row.
            return Response({"detail": "Article not found."}, status=status.HTTP_404_NOT_FOUND)

        from founder_articles import deletion, runs as saved_articles
        kept = saved_articles.article_of(ContentFactoryRun.objects.filter(
            organization=context.organization, run_id=article.source_run_id).first())
        if kept is not None:
            outcome = {"discarded": True, "articleId": str(article_id), "slug": article.slug,
                "keyword": article.primary_keyword, "cancelledRunIds": [article.source_run_id]}
            try:
                with library.local_commit("discard"):
                    deletion.delete(kept)
                    library.accept_local("discard", outcome)
            except deletion.NotPossible as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
            return Response(outcome, status=status.HTTP_200_OK)

        members = library.discard_members()
        if members is None:
            members = _written_article_lineage_members(article, context.organization)

        if article.publish_status == ArticlePublishStatus.PR_OPEN:
            return Response(
                {"detail": "This article has an open GitHub pull request. Close the PR first, then discard."},
                status=status.HTTP_409_CONFLICT,
            )
        if article.publish_status in {ArticlePublishStatus.MERGED, ArticlePublishStatus.LIVE}:
            return Response(
                {"detail": "This article is already merged or live on your site and can't be discarded."},
                status=status.HTTP_409_CONFLICT,
            )

        # Remote cancels are best-effort and happen outside the transaction;
        # terminal runs legitimately refuse (409) and that must not block the
        # local discard — unlike the drafts group-cancel, the publish_status
        # gate above is the protection here.
        remote_results = {}
        actor_id = founder_actor_id_for_user(request.user)
        for member in members:
            remote_results[member.pk] = _call_content_factory_run_action(
                run_id=member.run_id,
                action="cancel",
                payload={
                    "request_source": CONTENT_FACTORY_REQUEST_SOURCE,
                    "slack_user_id": actor_id,
                    "reason": "article_discarded",
                    **cancellation_request_fields("article_discarded", "owner"),
                },
                workflow=member.workflow,
                timeout=(2, 8),
                transport_errors_are_pending=True,
            )
            library.discard_cancel_response(member.run_id, remote_results[member.pk])

        cancelled_run_ids = []
        keyword_text = article.primary_keyword
        slug = article.slug
        with library.local_commit("discard"):
            for member in members:
                _cancel_local_article_run(
                    run=member,
                    organization=context.organization,
                    remote_data=remote_results.get(member.pk),
                    cancellation_reason="article_discarded",
                    cancelled_by="owner",
                )
                cancelled_run_ids.append(member.run_id)
            _delete_written_article(article)
            library.accept_local("discard", {"discarded": True, "articleId": str(article_id),
                "slug": slug, "keyword": keyword_text, "cancelledRunIds": cancelled_run_ids})

        logger.info(
            "written_article_discarded org=%s article=%s slug=%s cancelled_runs=%s",
            context.organization.pk,
            article_id,
            slug,
            ",".join(cancelled_run_ids) or "none",
        )
        return Response(
            {
                "discarded": True,
                "articleId": str(article_id),
                "slug": slug,
                "keyword": keyword_text,
                "cancelledRunIds": cancelled_run_ids,
            },
            status=status.HTTP_200_OK,
        )


class VibeMarketingSettingsView(APIView):
    def put(self, request):
        from . import founder_library_commands as library
        if library.settings_candidate(request):
            context, error = _resolve_context_or_response(request, require_domain=True)
            if error:
                return error
            if library.applies(request, context, authors=True):
                return library.external(request=request, context=context, action="authors", resource=context.company.pk,
                    invoke=lambda: self.put(request))
        from founder_tools.profile_fields import validate_profile_fields
        from rest_framework.exceptions import ValidationError

        validate_profile_fields(request.data)
        # Validate the founder's article voice before any write; absent leaves it unchanged.
        self.voice_submitted = "articleVoice" in request.data or "article_voice" in request.data
        self.prepared_voice = None
        if self.voice_submitted:
            raw_voice = request.data.get("articleVoice", request.data.get("article_voice"))
            if raw_voice is not None:
                try:
                    self.prepared_voice = validate_article_voice(raw_voice)
                except ArticleVoiceError as exc:
                    raise ValidationError({"articleVoice": str(exc)}) from exc
        mode = request.data.get("articleDeliveryMode", request.data.get("article_delivery_mode"))
        if mode is not None and mode not in {"review_draft", "publish_code", "content_only"}:
            raise ValidationError({"articleDeliveryMode": "Choose a supported article delivery mode."})
        # Copy pasted photo links into MLAI storage before the settings
        # transaction opens, so remote fetches never hold database locks.
        self.prepared_authors = None
        if "authors" in request.data or "authorsData" in request.data:
            prepared = self._authors_with_stored_photos(request)
            if isinstance(prepared, Response):
                return prepared
            self.prepared_authors = prepared
        try:
            saved = self._save_settings(request)
        except CompanyDomainClaimedError as exc:
            # The settings transaction has rolled back, so the alert is kept (IF-09).
            return _domain_claimed_response(request, exc)
        if isinstance(saved, Response):
            return saved
        payload = _serialize_bootstrap(saved, request=request)
        if self.prepared_authors is not None and isinstance(payload, dict):
            # Workstream 5: once the save has committed, warn (never block) about
            # bio sentences the site's About page does not state. Off by default.
            from .author_bio_check import author_bio_warnings
            try:
                warning = author_bio_warnings(self.prepared_authors,
                                              getattr(getattr(saved, "organization", None), "domain", ""))
            except Exception:  # noqa: BLE001 - a warning must never fail a saved profile
                logger.warning("author_bio_check_failed", exc_info=True)
                warning = None
            if warning is not None:
                payload = {**payload, "authorBioCheck": warning}
        return Response(payload, status=status.HTTP_200_OK)

    @staticmethod
    def _authors_with_stored_photos(request):
        """Submitted authors with every new external photo link replaced by an MLAI-stored copy."""
        from content_factory.author_photos import AuthorPhotoError, store_author_photos

        _profile, company, error_response = _resolve_profile_company_or_response(request)
        if error_response:
            return error_response
        previous = []
        if company.organization_id:
            previous = normalize_authors(OrganizationContentConfig.objects.filter(
                organization_id=company.organization_id).values_list("authors", flat=True).first())
        from .founder_library_commands import before_author_photos
        before_author_photos()
        try:
            return store_author_photos(
                normalize_authors(request.data.get("authors", request.data.get("authorsData"))),
                previous=previous,
                company_id=company.id,
                organization_id=company.organization_id,
                user=request.user,
            )
        except AuthorPhotoError as exc:
            return Response({"detail": str(exc), "code": exc.code, "field": "authors",
                             "authorId": exc.author_id}, status=exc.status)

    @transaction.atomic
    @atomic_author_settings
    def _save_settings(self, request):
        _profile, company, error_response = _resolve_profile_company_or_response(request)
        if error_response:
            return error_response

        from . import website_research
        previous_domain = company.domain
        website_research.check_edit(company, request.data)
        domain = normalize_company_domain(request.data.get("domain") or company.domain)
        if domain:
            is_admin = bool(
                getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False)
            )
            try:
                # Rename the org in place when a domain edit is safe; otherwise a
                # re-point strands the org's data and needs explicit confirmation.
                apply_company_domain_change(
                    company,
                    domain,
                    user=None if is_admin and not website_research.enabled() else request.user,
                    confirmed=_request_flag(request, "confirm_domain_change", "confirmDomainChange"),
                )
            except CompanyDomainChangeBlocked as exc:
                transaction.set_rollback(True)
                return Response(
                    {
                        "detail": str(exc),
                        "code": "company_domain_change_moves_data",
                        "field": "domain",
                        "companyId": str(exc.company.id),
                        "currentDomain": exc.current_domain,
                        "newDomain": exc.new_domain,
                        "data": exc.data_summary,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
        company_name = str(request.data.get("company_name") or request.data.get("companyName") or company.name).strip()
        if company_name and company.name != company_name:
            company.name = company_name
        if "location" in request.data:
            company.location = str(request.data.get("location") or "").strip()
        if "abn" in request.data:
            # Settings updates don't grant registration; if the ABN changes, any prior
            # verification is dropped so it can't outlive the ABN it was tied to.
            set_unverified_company_abn(company, request.data.get("abn"))
        if domain:
            company.domain = domain
            company.save()
            organization = ensure_company_organization(company)
            if previous_domain != domain or "publicUrl" in request.data:
                try:
                    website_research.record_site(company, request.user, request.data.get("publicUrl"),
                                                 chat_access=request.path.startswith("/api/v1/my-startup/"))
                except CompanyDomainChangeBlocked as exc:
                    transaction.set_rollback(True)
                    return Response({"code": "company_domain_change_moves_data", "data": exc.data_summary}, status=409)
        else:
            transaction.set_rollback(True)
            return Response({"detail": "Domain is required before saving Vibe Marketing settings."}, status=status.HTTP_400_BAD_REQUEST)

        if request.data.get("brand_name") or request.data.get("brandName"):
            organization.name = str(request.data.get("brand_name") or request.data.get("brandName")).strip()
            organization.save(update_fields=["name"])

        if "company_linkedin_url" in request.data or "companyLinkedInUrl" in request.data:
            try:
                organization.company_linkedin_url = normalize_company_linkedin_url(
                    request.data.get("company_linkedin_url", request.data.get("companyLinkedInUrl"))
                )
            except ValueError as exc:
                transaction.set_rollback(True)
                return Response({"detail": str(exc), "field": "companyLinkedInUrl"}, status=status.HTTP_400_BAD_REQUEST)

        if "competitors" in request.data:
            organization.competitors = _camel_list(request.data.get("competitors"))
        if "seed_keywords" in request.data or "seedKeywords" in request.data:
            organization.seed_keywords = _camel_list(request.data.get("seed_keywords", request.data.get("seedKeywords")))
        organization.save(update_fields=["competitors", "seed_keywords", "company_linkedin_url"])

        config = _get_config(organization)
        config_fields = _assign_config_actor(config, request.user)
        config.brand_name = request.data.get("brand_name", request.data.get("brandName", config.brand_name))
        config.company_context = request.data.get("company_context", request.data.get("companyContext", config.company_context))
        config.article_delivery_mode = request.data.get(
            "article_delivery_mode",
            request.data.get("articleDeliveryMode", config.article_delivery_mode),
        )
        daily_enabled_submitted = "daily_discovery_enabled" in request.data or "dailyDiscoveryEnabled" in request.data
        if daily_enabled_submitted:
            config.daily_discovery_enabled = _bool_from_request(
                request.data.get("daily_discovery_enabled", request.data.get("dailyDiscoveryEnabled"))
            )
        if request.data.get("default_timezone") or request.data.get("defaultTimezone"):
            config.default_timezone = request.data.get("default_timezone") or request.data.get("defaultTimezone")
        if "authors" in request.data or "authorsData" in request.data:
            prepared_authors = getattr(self, "prepared_authors", None)
            config.authors = prepared_authors if prepared_authors is not None else normalize_authors(
                request.data.get("authors", request.data.get("authorsData")))
        if "default_author_id" in request.data or "defaultAuthorId" in request.data:
            config.default_author_id = str(
                request.data.get("default_author_id", request.data.get("defaultAuthorId")) or ""
            ).strip()
        if daily_enabled_submitted and config.daily_discovery_enabled:
            quote_error = _quoted_price_response(request,
                cost_points=get_content_factory_research_cost_points(organization.domain, 3))
            if quote_error is not None:
                transaction.set_rollback(True)
                return quote_error
            check = _daily_research_check(organization, config)
            if not check["ready"]:
                transaction.set_rollback(True)
                return Response({"detail": DAILY_RESEARCH_NEEDS[check["lockedReason"]], "checks": {"dailyAutomation": check}},
                                status=status.HTTP_400_BAD_REQUEST)
        field_aliases = {
            "brand_name": ("brand_name", "brandName"),
            "company_context": ("company_context", "companyContext"),
            "article_delivery_mode": ("article_delivery_mode", "articleDeliveryMode"),
            "daily_discovery_enabled": ("daily_discovery_enabled", "dailyDiscoveryEnabled"),
            "default_timezone": ("default_timezone", "defaultTimezone"),
            "authors": ("authors", "authorsData"),
            "default_author_id": ("default_author_id", "defaultAuthorId"),
        }
        config_fields.extend(field for field, aliases in field_aliases.items()
                             if any(alias in request.data for alias in aliases))
        if config_fields:
            config.save(update_fields=list(dict.fromkeys([*config_fields, "updated_at"])))
        if getattr(self, "voice_submitted", False):
            save_article_voice(organization, self.prepared_voice)
        if daily_enabled_submitted:
            # The automation is what runs every day; the saved switch follows it.
            from content_factory.models import ResearchAutomation, ResearchAutomationStatus
            from integrations.services.notification_channels import ensure_research_automation_for_org

            if config.daily_discovery_enabled:
                automation, _channels = ensure_research_automation_for_org(
                    organization=organization,
                    user=request.user,
                    timezone_name=config.default_timezone or "",
                    enabled=True,
                    config=config,
                )
                if automation is None:
                    transaction.set_rollback(True)
                    return Response({"detail": DAILY_RESEARCH_NEEDS["delivery_channel_required"]},
                                    status=status.HTTP_400_BAD_REQUEST)
            else:
                from integrations.services.daily_research_policy import record_manual_pause
                record_manual_pause(organization)
                ResearchAutomation.objects.filter(
                    organization=organization,
                    status=ResearchAutomationStatus.ACTIVE,
                ).update(status=ResearchAutomationStatus.PAUSED)
        apply_shared_startup_details(user=request.user, company=company, data=request.data)

        refreshed_context = get_founder_company_context(
            request.user, company_id=company.id, persist_active=True
        )
        return refreshed_context


def _domain_claimed_response(request, exc):
    """Refuse a startup save or autofill whose domain another founder's startup holds (IF-09).

    Called outside any transaction that rolled back, so the queued
    domain_claim_disputed alert is kept. The body never names the owner.
    """
    queue_domain_claim_alert(organization=exc.organization, claimant_user_id=request.user.id)
    response = exc.response()
    if str(getattr(request, "path", "")).startswith("/api/v1/my-startup/"):
        try:
            from founder_tools.startup_team import issue_join_reference
        except (ImportError, AttributeError):
            issue_join_reference = None
        if issue_join_reference is not None:
            reference = issue_join_reference(user=request.user, organization=exc.organization)
            if reference:
                response.data = {**response.data, "joinReference": reference}
    return response


class VibeMarketingAutofillView(APIView):
    def post(self, request):
        profile = get_or_create_founder_profile(request.user)
        if profile.role != profile.ROLE_FOUNDER:
            return Response({"detail": "Only founders can access Vibe Marketing."}, status=status.HTTP_403_FORBIDDEN)

        from .website_research import route_action
        routed = route_action(request, _company_id_from_request(request))
        if routed is not None:
            return routed
        company_name = str(request.data.get("company_name") or request.data.get("companyName") or "").strip()
        domain = normalize_company_domain(request.data.get("domain"))
        draft_mode = _request_flag(request, "draft_mode", "draftMode")
        draft_only = _request_flag(request, "draft_only", "draftOnly")
        if draft_only:
            from content_factory.startup_research_draft import research_draft_values
            research_draft_values(request.data)
        # P1.5 (IF-P1-07): researchDepth "first_profile" is honoured only with
        # MY_STARTUP_ONE_FIELD_START_ENABLED; every other request gets
        # (None, False).
        from content_factory.startup_first_profile import derive_company_name, first_profile_gate
        first_profile_company, refuse_no_website = first_profile_gate(
            profile, request.data, _company_id_from_request(request))
        # During rollback the legacy gate may be off, or the owner may be
        # attaching a website to a manual company. Neither permits a second
        # chargeable dispatch for a managed first-profile request.
        candidate = first_profile_company
        depth = str(request.data.get("researchDepth") or request.data.get("research_depth") or "").strip()
        if candidate is None and depth == "first_profile" and _company_id_from_request(request):
            from django.core.exceptions import ValidationError as InvalidCompany
            try:
                candidate = membership.companies_for_user(request.user).select_related("organization").filter(
                    pk=_company_id_from_request(request)).first()
            except (InvalidCompany, ValueError, TypeError):
                candidate = None
        if candidate is not None and candidate.organization_id:
            from .startup_intake_lookup import legacy_start
            managed = legacy_start(candidate)
            if managed is not None:
                return managed
        if refuse_no_website:
            return Response({"detail": "Add your website first.", "reason": "no_website"},
                            status=status.HTTP_409_CONFLICT)
        if first_profile_company is not None:
            # The company already exists: its name and website are the defaults.
            domain = domain or normalize_company_domain(first_profile_company.domain)
            company_name = company_name or str(first_profile_company.name or "").strip() or derive_company_name(domain)
        if not company_name:
            return Response({"detail": "Company name is required for autofill."}, status=status.HTTP_400_BAD_REQUEST)
        if not domain:
            return Response({"detail": "Website domain is required for autofill."}, status=status.HTTP_400_BAD_REQUEST)
        if (draft_mode and not draft_only and first_profile_company is None
                and not str(request.data.get("location") or "").strip()):
            return Response(
                {"detail": "Startup location is required to draft your profile.", "field": "location"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Binding the company can still meet a claim that raced the check above
        # (a confirmed domain change, or an existing organisation's history).
        # The writes roll back first; only then is the dispute queued.
        try:
            with transaction.atomic():
                if draft_only:
                    from founder_tools.profile_fields import lock_research_profile
                    profile = lock_research_profile(profile)
                company_id = _company_id_from_request(request)
                create_new = _request_flag(request, "create_new", "createNew")
                confirm_domain_change = _request_flag(request, "confirm_domain_change", "confirmDomainChange")
                if company_id:
                    try:
                        company = membership.companies_for_user(request.user).get(pk=company_id)
                    except VibeRaisingCompany.DoesNotExist:
                        return Response({"detail": "Company not found."}, status=status.HTTP_404_NOT_FOUND)
                elif create_new:
                    company = None
                else:
                    company = resolve_active_company(profile)

                if company is not None:
                    company = membership.lock_company_edit(request.user, company)
                staff = getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False)
                if not staff and not domain_is_available_to(request.user, domain):
                    from founder_tools.services import user_may_use_organization

                    existing = claimed_organization(domain)
                    if existing is None or not user_may_use_organization(request.user, existing):
                        raise CompanyDomainClaimedError(existing)
                    if (create_new or company is None or company.organization_id != existing.pk
                            or normalize_company_domain(company.domain) != domain):
                        return Response({"code": "duplicate_company_domain", "field": "domain",
                                         "detail": "Select the existing startup to research this website."},
                                        status=status.HTTP_409_CONFLICT)

                if company is not None and company.organization_id:
                    from .website_research import current as current_review
                    from urllib.parse import urlsplit
                    active_review = current_review(company.organization)
                    if active_review and (not draft_only
                            or urlsplit(active_review["publicUrl"]).path not in ("", "/")
                            or active_review["phase"] in ("queued", "running")):
                        # A legacy domain-only draft cannot safely read a subproject.
                        return Response({"code": "startup_research_in_progress" if active_review["phase"] in
                                         ("queued", "running") else "open_website_research"}, status=409)
                gate_response, gate_balance = _require_roo_points_for_ai_agent(
                    request.user, domain=domain, action="startup_autofill",
                )
                if gate_response is not None:
                    return gate_response

                # Autofill used to adopt whatever company was active and rewrite its
                # name/domain in place — so "researching" a second startup destroyed
                # the first one. Changing an existing company's domain now requires
                # an explicit confirmation (or create_new to register a sibling).
                if company is not None:
                    existing_domain = normalize_company_domain(company.domain)
                    if draft_only and existing_domain != domain:
                        return Response({"detail": "Save the changed website before researching this startup.",
                                         "code": "startup_research_domain_unsaved", "field": "domain"},
                                        status=status.HTTP_409_CONFLICT)
                    if existing_domain and existing_domain != domain and not confirm_domain_change:
                        return Response(
                            {
                                "detail": (
                                    f"{company.name or 'Your current company'} is registered on "
                                    f"'{existing_domain}'. Confirm the domain change, or register "
                                    "this as a new company instead."
                                ),
                                "code": "company_domain_change_requires_confirmation",
                                "field": "domain",
                                "companyId": str(company.id),
                                "companyName": company.name,
                                "existingDomain": existing_domain,
                                "submittedDomain": domain,
                            },
                            status=status.HTTP_409_CONFLICT,
                        )

                try:
                    assert_company_domain_available(
                        profile, domain, exclude_company_id=company.id if company else None
                    )
                except DuplicateCompanyDomainError as exc:
                    from founder_tools.profile_fields import is_research_workspace
                    if draft_only and create_new and is_research_workspace(exc.existing_company):
                        # Recover the same owned hidden workspace if a start response
                        # was lost. Never adopt a saved startup via createNew.
                        company = exc.existing_company
                    else:
                        return Response(
                            {"detail": str(exc), "code": "duplicate_company_domain", "field": "domain",
                             "companyId": str(exc.existing_company.id)}, status=status.HTTP_409_CONFLICT,
                        )

                if company is None:
                    company = VibeRaisingCompany.objects.create(
                        profile=profile,
                        name=company_name,
                        domain=domain,
                        location=str(request.data.get("location") or "").strip(),
                        abn=None if draft_mode else str(request.data.get("abn") or "").strip() or None,
                    )
                    if not draft_only:
                        profile.active_company = company
                        profile.save(update_fields=["active_company", "updated_at"])
                    else:
                        # Research needs an owned workspace for run scoping. It is
                        # not a saved startup until the profile is explicitly saved.
                        organization = ensure_company_organization(company)
                        config = _get_config(organization)
                        from founder_tools.profile_fields import PROFILE_KEY
                        strategy = dict(config.pillar_strategy or {})
                        strategy[PROFILE_KEY] = {**(strategy.get(PROFILE_KEY) or {}), "researchDraft": True}
                        config.pillar_strategy = strategy
                        config.save(update_fields=["pillar_strategy", "updated_at"])
                elif not draft_only:
                    # The founder confirmed this domain change (or it is unchanged):
                    # rename the org in place when safe so connections/runs/updates
                    # follow; a confirmed re-point is logged as stranding.
                    from .website_research import enabled as review_enabled, current as review_state
                    if domain != company.domain and (review_enabled() or review_state(company.organization)):
                        return Response({"code": "change_website_in_profile"}, status=409)
                    apply_company_domain_change(company, domain, user=request.user, confirmed=True)
                    company.name = company_name
                    company.domain = domain
                    if "location" in request.data:
                        company.location = str(request.data.get("location") or "").strip()
                    if not draft_mode and "abn" in request.data:
                        set_unverified_company_abn(company, request.data.get("abn"))
                    company.save(
                        update_fields=[
                            "name",
                            "domain",
                            "location",
                            "abn",
                            "registered",
                            "acn",
                            "entity_type_code",
                            "abr_verified_at",
                            "updated_at",
                        ]
                    )

                organization = ensure_company_organization(company)
                if organization is None:
                    transaction.set_rollback(True)
                    return Response({"detail": "Website domain is required for autofill."}, status=status.HTTP_400_BAD_REQUEST)

                try:
                    if not draft_only and not draft_mode:
                        apply_shared_startup_details(user=request.user, company=company, data=request.data)
                except ValueError as exc:
                    transaction.set_rollback(True)
                    return Response({"detail": str(exc), "field": "companyLinkedInUrl"}, status=status.HTTP_400_BAD_REQUEST)
        except CompanyDomainClaimedError as exc:
            return _domain_claimed_response(request, exc)

        context = get_founder_company_context(
            request.user, company_id=company.id, persist_active=not draft_only
        )
        company = context.company
        organization = context.organization
        config = _get_config(organization)
        actor_id = founder_actor_id_for_user(request.user)
        active_run = _active_startup_autofill_run_for_domain(organization.domain, company=company)
        if active_run is not None:
            prior = active_run.run_request or {}
            if (active_run.organization_id != organization.pk or str(prior.get("company_id")) != str(company.pk)
                    or prior.get("slack_user_id") != actor_id or bool(prior.get("draft_only")) != draft_only
                    or prior.get("research_version") == 1):
                active_run = None
        if active_run is not None and not draft_only:
            return _autofill_start_response(
                active_run, reused_active_run=True, research_company_id=company.id
            )

        startup_profile = _autofill_startup_profile_payload(organization)
        profile_fields = _autofill_profile_fields_payload(startup_profile)
        profile_fields["location"] = company.location
        profile_fields["abn"] = company.abn or ""
        existing_fields = {
            "brandName": config.brand_name or organization.name,
            "companyContext": config.company_context or "",
            "competitors": _camel_list(organization.competitors),
            "seedKeywords": _camel_list(organization.seed_keywords),
            "companyLinkedInUrl": organization.company_linkedin_url,
            "profileFields": profile_fields,
        }
        if draft_mode:
            # P1.5: with a first profile, a LinkedIn address is normalised or dropped, never rejected.
            from content_factory.startup_first_profile import first_profile_applies
            try:
                existing_fields = _autofill_draft_existing_fields(
                    existing_fields, request.data, drop_invalid=first_profile_applies(organization, config))
            except ValueError as exc:
                transaction.set_rollback(True)
                return Response({"detail": str(exc), "field": "companyLinkedInUrl"}, status=status.HTTP_400_BAD_REQUEST)
        payload = {
            "domain": organization.domain,
            "company_id": str(company.id),
            "organization_id": str(organization.id),
            "company_name": company.name,
            "brand_name": existing_fields["brandName"],
            "company_linkedin_url": existing_fields["companyLinkedInUrl"],
            "location": company.location,
            "abn": existing_fields["profileFields"].get("abn", company.abn) if draft_mode else company.abn,
            "existing_fields": existing_fields,
            "startup_profile": startup_profile,
            "editorial_catalog_version": ((config.pillar_strategy or {}).get("editorial_catalog") or {}).get("version", 0),
            "research_depth": "deep",
            "strict_deep_research": True,
            "min_direct_competitors": 3,
            "min_seed_keywords": 8,
            "target_seed_keywords": 12,
            "min_public_sources": 3,
            "persist": False,
            "slack_user_id": actor_id,
            "requested_by_slack_user_id": actor_id,
            "request_source": CONTENT_FACTORY_REQUEST_SOURCE,
        }
        if draft_only:
            from content_factory.startup_research_draft import research_draft_payload
            payload = research_draft_payload(payload, request.data)
            if create_new:
                payload["client_request_id"] = f"startup-profile-draft:{company.id}:{payload['draft_fingerprint']}"
            if active_run is not None:
                saved_request = active_run.run_request if isinstance(active_run.run_request, dict) else {}
                if saved_request.get("draft_fingerprint") == payload["draft_fingerprint"]:
                    return _autofill_start_response(active_run, reused_active_run=True, research_company_id=company.id)
                return Response({"detail": "Research is already running for this startup. Wait for it to finish before researching a new draft.",
                    "code": "startup_research_in_progress", "runId": active_run.run_id,
                    "researchCompanyId": str(company.id), "companyId": str(company.id)}, status=status.HTTP_409_CONFLICT)

        if draft_mode:
            # Profile drafts use the worker's faster evidence-grounded pass.
            # Generated answers remain reviewable client drafts until Save.
            payload["draft_mode"] = True
        first_profile_meta = None
        if first_profile_company is not None and first_profile_company.pk == company.pk:
            # IF-P1-07: a 90 s draft-mode pass with a fresh request id per
            # attempt; the homepage is read first so the profile is never empty.
            from content_factory.startup_first_profile import dispatch_homepage_meta, first_profile_payload
            payload = first_profile_payload(payload, company=company)
            first_profile_meta = dispatch_homepage_meta(organization)
        else:
            first_profile_company = None
        # The worker looks for competitors and search words there. A draft can name another place than the saved one.
        from content_factory.editorial_first_audience import market
        payload["country"] = market(payload["location"], organization.domain)
        _mark_roo_points_gate_authorized(
            payload,
            domain=organization.domain,
            action="startup_autofill",
            current_balance=gate_balance,
        )
        run = _queue_content_factory_run(
            endpoint="autofill",
            workflow="startup_autofill",
            context=context,
            config=config,
            payload=payload,
        )
        _record_free_setup_research(request.user, action="startup_autofill", gate_balance=gate_balance, run=run)
        if first_profile_company is not None:
            from content_factory.startup_first_profile import record_dispatch
            record_dispatch(organization, run, meta=first_profile_meta)
        return _autofill_start_response(
            run, reused_active_run=False, research_company_id=company.id
        )


def _baseline_published_articles(organization, *, limit=8):
    """Publicly reachable articles we wrote, for AI-citation checks.

    Only articles an AI assistant could actually cite qualify: a
    sitemap-confirmed live_url, or a merged/live article_url.
    """
    from django.db.models import Q

    articles = []
    rows = (
        current_articles(organization)
        .filter(
            Q(live_url__isnull=False) & ~Q(live_url="")
            | Q(
                publish_status__in=[ArticlePublishStatus.MERGED, ArticlePublishStatus.LIVE],
                article_url__isnull=False,
            )
        )
        .order_by("-pr_merged_at", "-created_at")[: limit * 2]
    )
    seen = set()
    for row in rows:
        url = (row.live_url or "").strip() or (row.article_url or "").strip()
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        articles.append({"url": url, "title": row.title, "keyword": row.primary_keyword})
        if len(articles) >= limit:
            break
    return articles


def _website_baseline_payload(*, context, config, user):
    """Build the same scoped, free-check inputs for manual and scheduled starts."""
    return {
        "domain": context.organization.domain,
        "company_name": context.company.name,
        "brand_name": config.brand_name or context.organization.name,
        "seed_keywords": list(context.organization.seed_keywords or []),
        "competitors": list(context.organization.competitors or []),
        "published_articles": _baseline_published_articles(context.organization),
        "slack_user_id": founder_actor_id_for_user(user),
        "requested_by_slack_user_id": founder_actor_id_for_user(user),
        "request_source": CONTENT_FACTORY_REQUEST_SOURCE,
    }


def _start_website_baseline(*, context, config, user):
    """Start one website check: free a few times in 24 hours, else for somebody with enough points."""
    free_reservation = None
    gate_response, gate_balance = _require_roo_points_for_ai_agent(user,
        domain=context.organization.domain, action='website_baseline')
    if gate_response is not None:
        return None, gate_response
    payload = _website_baseline_payload(context=context, config=config, user=user)
    payload['client_request_id'] = _mint_dispatch_client_request_id('website_baseline')
    from content_factory.billing import free_setup_actions, reserve_free_setup_use
    if (gate_balance is None and 'website_baseline' in free_setup_actions()
            and get_content_factory_ai_agent_required_points(context.organization.domain) > 0):
        free_reservation = reserve_free_setup_use(user, 'website_baseline', payload['client_request_id'])
    config.baseline_skipped_at = None
    config.baseline_skip_reason = ''
    config.save(update_fields=['baseline_skipped_at', 'baseline_skip_reason', 'updated_at'])
    _mark_roo_points_gate_authorized(payload, domain=context.organization.domain,
        action='website_baseline', current_balance=gate_balance)
    run = _queue_content_factory_run(endpoint='baseline', workflow='website_baseline',
        context=context, config=config, payload=payload)
    run_request = getattr(run, 'run_request', None)
    if (free_reservation is not None and run.status in FAILED_RUN_STATUSES
            and not (run_request if isinstance(run_request, dict) else {}).get('dispatch_pending_resolution')):
        from content_factory.billing import release_free_setup_use
        release_free_setup_use(user, 'website_baseline', free_reservation)
    elif free_reservation is None:
        _record_free_setup_research(user, action='website_baseline', gate_balance=gate_balance, run=run)
    if run.status == ContentFactoryRunStatus.COMPLETED:
        _persist_baseline_snapshot_from_payload(organization=context.organization, run=run)
    return run, None


class VibeMarketingBaselineView(APIView):
    def post(self, request):
        context, error_response = _resolve_context_or_response(request)
        if error_response:
            return error_response
        run, error_response = _start_website_baseline(context=context,
            config=_get_config(context.organization), user=request.user)
        if error_response is not None:
            return error_response
        return Response({'run_id': run.run_id, 'runId': run.run_id, 'status': run.status}, status=status.HTTP_202_ACCEPTED)


class VibeMarketingBaselineSkipView(APIView):
    def post(self, request):
        context, error_response = _resolve_context_or_response(request)
        if error_response:
            return error_response
        config = _get_config(context.organization)
        config.baseline_skipped_at = timezone.now()
        config.baseline_skip_reason = str(request.data.get("reason") or request.data.get("skipReason") or "Skipped during onboarding").strip()
        config.save(update_fields=["baseline_skipped_at", "baseline_skip_reason", "updated_at"])
        return Response(_serialize_bootstrap(context, request=request), status=status.HTTP_200_OK)


class VibeMarketingBaselineGoogleRefreshView(APIView):
    def post(self, request):
        context, error_response = _resolve_context_or_response(request)
        if error_response:
            return error_response
        snapshot = _latest_baseline_snapshot(context.organization)
        if not snapshot:
            return Response({"detail": "Run a website baseline before enriching it with Google data."}, status=status.HTTP_400_BAD_REQUEST)
        google_metrics = collect_verified_google_metrics(
            user=request.user,
            domain=context.organization.domain,
            organization=context.organization,
            ga4_property_id=request.data.get("ga4_property_id") or request.data.get("ga4PropertyId"),
        )
        snapshot = _merge_google_metrics_into_baseline(snapshot, google_metrics)
        return Response({"websiteBaseline": _serialize_baseline_snapshot(snapshot, _get_config(context.organization))}, status=status.HTTP_200_OK)


class VibeMarketingBaselineHistoryView(APIView):
    """Chronological baseline snapshots so the UI can chart real trends.

    Snapshots already accumulate one row per collection run; this is the read
    surface the compare-over-time product promise was missing.
    """

    MAX_POINTS = 24

    def get(self, request):
        context, error_response = _resolve_context_or_response(request)
        if error_response:
            return error_response
        snapshots = list(
            WebsiteBaselineSnapshot.objects.filter(organization=context.organization)
            .order_by("-collected_at", "-created_at")[: self.MAX_POINTS]
        )
        snapshots.reverse()
        return Response(
            {"snapshots": [_serialize_baseline_history_point(snapshot) for snapshot in snapshots]},
            status=status.HTTP_200_OK,
        )


def start_article_research(*, user, context, data, request_hash=None, request_prefix="vibe-research:", required_revision=None):
    """Execute the canonical owned operation for HTTP and MCP transports, and for a startup's first topics."""
    command = ContentCommand(user=user, data=data)
    config = _get_config(context.organization)
    from .research_workspace import RESET_DETAIL, research_paused
    if research_paused(config):
        return Response({"detail": RESET_DETAIL}, status=409)
    from .editorial_catalog import discovery_audience_context, CatalogConflict
    try:
        research_audience = discovery_audience_context(config.pillar_strategy, command.data)
    except (ValueError, CatalogConflict) as exc:
        return Response({"detail": str(exc)}, status=409)
    # Topic research has no dependency on a merged repository scaffold.
    payload = {
        "domain": context.organization.domain,
        "slack_user_id": founder_actor_id_for_user(command.user),
        "request_source": CONTENT_FACTORY_REQUEST_SOURCE,
    }
    content_island_slug = str(
        _request_value(command.data, "contentIslandSlug", "content_island_slug", default="") or ""
    ).strip()
    billing_refund_context = None
    if content_island_slug:
        from .custom_islands import resolve_island_discovery_scope
        try:
            island_scope = resolve_island_discovery_scope(context.organization, config, content_island_slug)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        content_island_name = island_scope["name"]
        content_island_keyword = island_scope["keyword"]
        content_island_icon_key = island_scope["icon_key"]
        content_island_color_key = island_scope["color_key"]
        island_context = island_scope["context"]
        try:
            requested_topic_count = int(
                _request_value(command.data, "requestedTopicCount", "requested_topic_count", default=4) or 4
            )
        except (TypeError, ValueError):
            requested_topic_count = 4
        payload.update(
            {
                "content_island_slug": content_island_slug,
                "content_island_name": content_island_name,
                "content_island_keyword": content_island_keyword or content_island_name,
                "content_island_icon_key": content_island_icon_key,
                "content_island_color_key": content_island_color_key,
                "content_island_context": island_context,
                "requested_topic_count": max(1, min(requested_topic_count, 8)),
            }
        )
    else:
        # Custom and general research use the same paid admission below.
        custom_topic_title = str(
            _request_value(command.data, "customTopicTitle", "custom_topic_title", default="") or ""
        ).strip()
        custom_topic_keyword = str(
            _request_value(command.data, "customTopicKeyword", "custom_topic_keyword", default="") or ""
        ).strip()
        custom_topic_context = str(
            _request_value(command.data, "customTopicContext", "custom_topic_context", default="") or ""
        ).strip()
        if custom_topic_title or custom_topic_keyword:
            try:
                custom_topic_count = int(
                    _request_value(command.data, "requestedTopicCount", "requested_topic_count", default=4) or 4
                )
            except (TypeError, ValueError):
                custom_topic_count = 4
            payload.update(
                {
                    "custom_topic_title": custom_topic_title,
                    "custom_topic_keyword": custom_topic_keyword or custom_topic_title,
                    "custom_topic_context": custom_topic_context,
                    "requested_topic_count": max(1, min(custom_topic_count, 8)),
                }
            )
    try:
        requested_count = int(_request_value(command.data, "requestedTopicCount", "requested_topic_count", default=4))
    except (TypeError, ValueError):
        requested_count = 4
    payload.setdefault("requested_topic_count", max(1, min(requested_count, 8)))
    if research_audience:
        payload["research_audience"] = research_audience
        payload["preferred_audience_id"] = research_audience["id"]
        payload["expected_editorial_catalog_version"] = _request_value(
            command.data, "expectedEditorialCatalogVersion", "expected_editorial_catalog_version")
    if request_hash:
        payload["mcp_request_hash"] = request_hash
        payload["mcp_company_id"] = str(context.company.pk)
    from .website_research import dispatch_snapshot
    payload.update(dispatch_snapshot(context.organization, config))
    if required_revision is not None and payload.get("accepted_profile_revision") != required_revision:
        return Response({"code": "stale_save"}, status=409)
    charged_user, article_request, billing_error = _charge_roo_points_for_content_island_topic_generation(
        command,
        context=context,
        payload=payload,
        first_topic_batch=True,
        request_prefix=request_prefix,
    )
    if billing_error is not None:
        return billing_error
    billing_refund_context = {
        "kind": CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION,
        "charged_user": charged_user,
        "article_request": article_request,
        "reason": "Vibe Marketing content-island topic generation queue did not start.",
    }
    run = _queue_content_factory_run(
        endpoint="discovery",
        workflow="auto_discovery",
        context=context,
        config=config,
        payload=payload,
        billing_refund_context=billing_refund_context,
    )
    if payload.get("custom_topic_keyword") and run.status not in {"failed", "blocked", "cancelled"}:
        from integrations.services.daily_research_policy import record_engagement
        record_engagement(context.organization, resume=False)
    response_payload = _run_start_payload(run)
    response_status = status.HTTP_503_SERVICE_UNAVAILABLE if run.status == ContentFactoryRunStatus.BLOCKED else status.HTTP_202_ACCEPTED
    return Response(response_payload, status=response_status)


class VibeMarketingDiscoveryView(APIView):
    def post(self, request):
        # P1.6 (IF-P1-08): no topic research is dispatched for a startup with
        # no website; its first topics come from its description.
        from .no_website_capabilities import NO_WEBSITE_TOPICS_REFUSAL, resolve_no_website_context
        if resolve_no_website_context(request) is not None:
            return Response(dict(NO_WEBSITE_TOPICS_REFUSAL), status=status.HTTP_409_CONFLICT)
        context, error_response = _resolve_context_or_response(request)
        if error_response:
            return error_response
        return start_article_research(user=request.user, context=context, data=request.data)


def _topic_selection_candidate_pool(organization, config):
    discovery_topic_runs = _recent_discovery_topic_runs_for_org(organization, config=config)
    declined_topic_feedback = list_topic_feedback(organization, feedback_type="declined", limit=100)
    declined_keyword_keys = {
        normalize_topic_feedback_keyword(item.keyword)
        for item in declined_topic_feedback
        if normalize_topic_feedback_keyword(item.keyword)
    }
    coverage_memory = build_topic_coverage_memory(organization)
    written_memory = _written_topic_memory(organization)
    topic_candidates = _canonicalize_topic_candidate_ids(
        _topic_candidates_from_runs(
            discovery_topic_runs,
            organization=organization,
            declined_keyword_keys=declined_keyword_keys,
            coverage_memory=coverage_memory,
            written_memory=written_memory,
        ),
        namespace="topic",
    )
    hidden_candidates = _canonicalize_topic_candidate_ids(
        _topic_candidates_from_runs(
            discovery_topic_runs,
            organization=organization,
            include_written=True,
            declined_keyword_keys=declined_keyword_keys,
            coverage_memory=coverage_memory,
            written_memory=written_memory,
        ),
        namespace="hidden",
    )
    topic_pillars = _canonicalize_topic_pillars(
        _topic_pillars_for_bootstrap(
            organization,
            config,
            declined_keyword_keys=declined_keyword_keys,
            coverage_memory=coverage_memory,
            titles=_researched_titles(discovery_topic_runs),
        )
    )
    pillar_candidates = [
        candidate
        for pillar in topic_pillars
        for candidate in pillar.get("topicCandidates") or []
        if isinstance(candidate, dict)
    ]
    return [*topic_candidates, *pillar_candidates, *hidden_candidates]


def _candidate_namespace_prefix(candidate_id):
    candidate_id = str(candidate_id or "").strip()
    for prefix in ("topic:", "hidden:", "pillar:"):
        if candidate_id.startswith(prefix):
            return prefix
    return ""


def _selection_candidate_text_keys(candidate):
    return {
        key
        for key in (
            normalize_topic_feedback_keyword(candidate.get("keyword")),
            normalize_topic_feedback_keyword(candidate.get("title")),
        )
        if key
    }


def _submitted_selection_text_keys(submitted):
    if not isinstance(submitted, dict):
        return set()
    return {
        key
        for key in (
            normalize_topic_feedback_keyword(submitted.get("target_keyword") or submitted.get("targetKeyword")),
            normalize_topic_feedback_keyword(submitted.get("topic")),
            normalize_topic_feedback_keyword(submitted.get("selected_title") or submitted.get("selectedTitle")),
            normalize_topic_feedback_keyword(submitted.get("custom_title") or submitted.get("customTitle")),
        )
        if key
    }


def _submitted_selection_source_run_id(submitted):
    if not isinstance(submitted, dict):
        return ""
    return str(
        submitted.get("source_run_id")
        or submitted.get("sourceRunId")
        or submitted.get("source_discovery_run_id")
        or submitted.get("sourceDiscoveryRunId")
        or ""
    ).strip()


def _resolve_topic_selection_candidate_by_submission(candidates, *, requested_id, submitted):
    submitted_keys = _submitted_selection_text_keys(submitted)
    if not submitted_keys:
        return None
    namespace_prefix = _candidate_namespace_prefix(requested_id)
    source_run_id = _submitted_selection_source_run_id(submitted)
    matches = []
    for candidate in candidates:
        candidate_id = str(candidate.get("id") or "").strip()
        if namespace_prefix and not candidate_id.startswith(namespace_prefix):
            continue
        if source_run_id and str(candidate.get("sourceRunId") or candidate.get("source_run_id") or "").strip() != source_run_id:
            continue
        if submitted_keys & _selection_candidate_text_keys(candidate):
            matches.append(candidate)
    return matches[0] if len(matches) == 1 else None


def _topic_selection_candidates_for_source(organization, config, source_run_id):
    """Keep a reviewed discovery's identity when dashboard deduplication picks another run."""
    from .research_workspace import current_research_runs
    rows = ContentFactoryRun.objects.filter(
        organization=organization,
        domain=organization.domain,
        run_id=source_run_id,
        workflow__in=DISCOVERY_WORKFLOWS,
        status__in=DISCOVERY_TOPIC_CANDIDATE_STATUSES,
    )
    from .website_research import for_current_profile
    source = current_research_runs(for_current_profile(rows, organization, config), config).first()
    if source is None:
        return []
    declined = {
        normalize_topic_feedback_keyword(item.keyword)
        for item in list_topic_feedback(organization, feedback_type="declined", limit=100)
    }
    # Resolve this run before keyword deduplication can replace its title and
    # source with a historical discovery. Current decline, coverage and keyword
    # availability checks still apply to the saved candidates. The results of a
    # search that a founder started are the ones its own page offers.
    from .island_research import topic_research_by_founder
    asked = topic_research_by_founder(source)
    candidates = _enrich_topic_candidates(
        organization,
        _topic_candidates_from_runs([source], all_results=asked),
        declined_keyword_keys=declined,
        asked=asked,
    )
    return _canonicalize_topic_candidate_ids(candidates, namespace="topic")


def _resolve_topic_selection_candidate(organization, config, topic_candidate_id, *, submitted=None):
    requested_id = str(topic_candidate_id or "").strip()
    if not requested_id:
        return None
    source_run_id = _submitted_selection_source_run_id(submitted)
    if source_run_id and requested_id.startswith("topic:run:"):
        expected_prefix = f"topic:run:{_topic_candidate_id_part(source_run_id, fallback='source')}:"
        if not requested_id.startswith(expected_prefix):
            return None
        candidates = _topic_selection_candidates_for_source(organization, config, source_run_id)
    else:
        candidates = _topic_selection_candidate_pool(organization, config)
    exact_matches = [candidate for candidate in candidates if str(candidate.get("id") or "").strip() == requested_id]
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(exact_matches) > 1:
        return None
    raw_matches = [
        candidate
        for candidate in candidates
        if requested_id
        in {
            str(candidate.get("rawCandidateId") or "").strip(),
            str(candidate.get("raw_candidate_id") or "").strip(),
        }
    ]
    if len(raw_matches) == 1:
        return raw_matches[0]
    return _resolve_topic_selection_candidate_by_submission(
        candidates,
        requested_id=requested_id,
        submitted=submitted,
    )


def _selection_text_key(value):
    return normalize_topic_feedback_keyword(value)


def _article_selection_conflicts(*, submitted, resolved, stored=False):
    """What the page sent that isn't what its topic says.

    A stored topic is its search words: a research that ends while the page is open can write it a better title, and
    the press is still for the same topic.
    """
    conflicts = {}
    for field_name, expected in resolved.items():
        actual = str(submitted.get(field_name) or "").strip()
        if not actual:
            continue
        if _selection_text_key(actual) != _selection_text_key(expected):
            conflicts[field_name] = {"submitted": actual, "resolved": expected}
    if stored and _selection_text_key(submitted.get("target_keyword")) == _selection_text_key(resolved["target_keyword"]):
        for field_name in ("topic", "selected_title", "custom_title"):
            conflicts.pop(field_name, None)
    return conflicts


def start_article_generation(*, user, context, data, request_hash=None, notification_context=None):
    """Execute the canonical owned operation for HTTP and MCP transports."""
    from content_factory.service_capabilities import require_writable
    require_writable()
    command = ContentCommand(user=user, data=data)
    config = _get_config(context.organization)
    from .discovery_handoff import pending_selection, previously_started_article, selection_request_id
    source_id = str(_request_value(command.data, "source_run_id", "sourceRunId", default="") or "").strip()
    request_id = _request_value(command.data, "client_request_id", "clientRequestId", default="")
    if source_id and request_id == selection_request_id(context.organization.pk, source_id):
        selection = pending_selection(config)
        candidate_id = _request_value(command.data, "topic_candidate_id", "topicCandidateId", default="")
        if (selection is None or selection[0].run_id != source_id
                or not any(candidate["id"] == candidate_id for candidate in selection[1])):
            previous = previously_started_article(config, source_id, candidate_id, request_id, user)
            if previous:
                return Response({"run_id": previous.run_id, "runId": previous.run_id, "status": previous.status},
                    status=status.HTTP_202_ACCEPTED)
            return Response({"detail": "These topic choices changed. Open your saved topics to continue.",
                "field": "topicCandidateId", "reason": "topic_changed"}, status=status.HTTP_409_CONFLICT)
    from .content_first_article import FirstArticleRefusal, require_website, with_current_plan, with_described_customer
    try:
        require_website(config)
        data = with_described_customer(context, user, config, command.data)
        if request_hash is None:  # Pressed by a person, who read what the page says.
            data = with_current_plan(context, user, config, data)
        command = ContentCommand(user=command.user, data=data)
    except FirstArticleRefusal as refusal:
        return Response(refusal.body(), status=refusal.status)
    # Written without the website, then read, changed and published from the copy we keep.
    from founder_articles import runs as saved_articles
    from .portable_drafts import PORTABLE_CONSENT
    command = ContentCommand(user=command.user, data=saved_articles.request_of(command.data))
    selected_title = str(
        _request_value(command.data, "selected_title", "selectedTitle", "candidate_title", "candidateTitle", default="")
        or ""
    ).strip()
    custom_title = str(
        _request_value(command.data, "custom_title", "customTitle", "title", "titleAngle", default="") or ""
    ).strip()
    topic_value = str(_request_value(command.data, "topic", default="") or "").strip()
    target_keyword = str(
        _request_value(
            command.data,
            "target_keyword",
            "targetKeyword",
            "custom_keyword",
            "customKeyword",
            "keyword",
            "candidate_keyword",
            "candidateKeyword",
            default="",
        )
        or ""
    ).strip()
    topic_candidate_id = str(_request_value(command.data, "topic_candidate_id", "topicCandidateId", default="") or "").strip()
    is_custom_topic = not topic_candidate_id or topic_candidate_id == "__custom__"
    client_source_run_id = str(
        _request_value(
            command.data,
            "source_run_id",
            "sourceRunId",
            "source_discovery_run_id",
            "sourceDiscoveryRunId",
            default="",
        )
        or ""
    ).strip()
    client_selection = {
        "topic": topic_value,
        "selected_title": selected_title,
        "custom_title": custom_title,
        "target_keyword": target_keyword,
        "source_run_id": client_source_run_id,
    }
    selected_candidate = None
    selection_conflicts = {}
    if not is_custom_topic:
        selected_candidate = _resolve_topic_selection_candidate(
            context.organization,
            config,
            topic_candidate_id,
            submitted=client_selection,
        )
        if not selected_candidate:
            return Response(
                {
                    "detail": "That topic is no longer available. Choose another topic or enter a custom one.",
                    "reason": "topic_gone",
                    "field": "topicCandidateId",
                    "topicCandidateId": topic_candidate_id,
                },
                status=status.HTTP_409_CONFLICT,
            )
        resolved_title = str(selected_candidate.get("title") or selected_candidate.get("keyword") or "").strip()
        resolved_keyword = str(selected_candidate.get("keyword") or resolved_title or "").strip()
        resolved_source_run_id = str(selected_candidate.get("sourceRunId") or "").strip()
        selection_conflicts = _article_selection_conflicts(
            submitted=client_selection,
            resolved={
                "topic": resolved_title,
                "selected_title": resolved_title,
                "custom_title": resolved_title,
                "target_keyword": resolved_keyword,
                "source_run_id": resolved_source_run_id,
            },
            stored=selected_candidate.get("source") == "researched_keyword",
        )
        if selection_conflicts:
            logger.warning(
                "vibe_marketing_topic_selection_conflict domain=%s topic_candidate_id=%s conflicts=%s",
                context.organization.domain,
                topic_candidate_id,
                selection_conflicts,
            )
            return Response(
                {
                    "detail": "This topic changed after the page was opened. Choose it again from your topics.",
                    "reason": "topic_changed",
                    "field": "topicCandidateId",
                    "topicCandidateId": topic_candidate_id,
                    "conflicts": selection_conflicts,
                },
                status=status.HTTP_409_CONFLICT,
            )
        selected_title = resolved_title
        custom_title = ""
        topic_value = resolved_title
        target_keyword = resolved_keyword
    topic = selected_title or custom_title or topic_value or target_keyword
    if not (selected_title or custom_title or topic_value or target_keyword):
        return Response(
            {
                "detail": "Choose a discovered topic or enter a custom title or keyword before generating an article.",
                "reason": "invalid_topic",
                "field": "topicCandidateId",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    coverage_match = match_covered_topic(
        organization=context.organization,
        keyword=target_keyword or topic,
        title=selected_title or custom_title or topic,
        order=request_id,
        skips=False,        # Whoever presses "write" asks for it, whatever they passed over before.
    )
    distinct_custom_task = False
    if coverage_match and custom_title and not selected_candidate and coverage_match.article:
        from .article_editorial import custom_article_has_distinct_task
        try:
            reviewed_brief = article_brief_for_catalog(config.pillar_strategy, command.data)
            distinct_custom_task = custom_article_has_distinct_task(context.organization, coverage_match.article, reviewed_brief, custom_title)
        except ValueError:
            pass  # The normal admission validation supplies the actionable error.
    if coverage_match and not distinct_custom_task:
        written_article = coverage_match.article
        reason, detail = (
            ("topic_at_work", "An article about this topic is being written now.")
            if coverage_match.reason == AT_WORK
            else ("topic_written", "This topic has already been written about.")
            if written_article or coverage_match.reason == "written_article"
            else ("topic_covered", "One of your articles covers this topic already.")
        )
        return Response(
            {
                "detail": f"{detail} Choose another one, or describe a different idea.",
                "reason": reason,
                "field": "topicCandidateId",
                "writtenArticle": _serialize_written_article(written_article) if written_article else None,
                "coveredTopic": _serialize_topic_coverage_match(coverage_match),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    source_run_id = str(selected_candidate.get("sourceRunId") or "").strip() if selected_candidate else None
    payload = {
        "domain": context.organization.domain,
        "slack_user_id": founder_actor_id_for_user(command.user),
        "topic": topic,
        "target_keyword": target_keyword or topic,
        "context": str(command.data.get("context") or ""),
        "github_repo": "",
        **PORTABLE_CONSENT,
        "source_run_id": source_run_id,
        "custom_title": selected_title or custom_title or None,
        "topic_candidate_id": None if is_custom_topic else topic_candidate_id,
        "topic_selection": {
            "topicCandidateId": None if is_custom_topic else topic_candidate_id,
            "resolved": {
                "id": selected_candidate.get("id") if selected_candidate else None,
                "rawCandidateId": selected_candidate.get("rawCandidateId") if selected_candidate else None,
                "title": selected_title or custom_title or topic,
                "keyword": target_keyword or topic,
                "sourceRunId": source_run_id or "",
                "source": selected_candidate.get("source") if selected_candidate else "custom",
            },
            "submitted": client_selection,
            "conflicts": selection_conflicts,
        },
        "request_source": CONTENT_FACTORY_REQUEST_SOURCE,
        "analytics_article_id": str(uuid.uuid4()),
        saved_articles.MARK: True,
    }
    if notification_context:
        payload["notification_context"] = notification_context
    # Resolve the explicit decision without dropping null/conflicting aliases
    # or treating an empty configured catalogue as legacy permission.
    # Plan B19: a start with no brief gets the server-built default (an already
    # approved customer profile only) or one founder question, never a bare
    # "configured catalog requires a brief" refusal. An explicit brief is
    # validated exactly as before.
    from .editorial_default_brief import start_brief, startup_country_and_name
    from .website_research import dispatch_snapshot
    payload.update(dispatch_snapshot(context.organization, config))
    try:
        country, startup_name = startup_country_and_name(context)
        start = start_brief(config.pillar_strategy, command.data, country=country, startup_name=startup_name,
                            reviewed_reader=payload.get("accepted_profile", {}).get("target_audience"))
    except ValueError as exc:
        return Response({"detail": str(exc), "reason": "plan_changed", "field": "editorialBrief"},
                        status=status.HTTP_400_BAD_REQUEST)
    if start.state == "ask":
        logger.info("vibe_marketing_article_brief_question org_id=%s audience_id=%s",
                    context.organization.pk, start.audience_id or "")
        return Response(start.ask_payload(), status=status.HTTP_409_CONFLICT)
    editorial_brief = start.brief
    if editorial_brief is not None:
        payload["editorial_brief"] = editorial_brief
    payload["analytics_config"] = public_analytics_config(
        context.organization, analytics_article_id=payload["analytics_article_id"])
    # Byline: resolve the per-article author pick (else the org default) and carry the resolved
    # profile so content-factory's renderer stamps the right author for this run.
    article_authors = normalize_authors(config.authors)
    requested_author_id = str(_request_value(command.data, "author_id", "authorId", default="") or "").strip()
    effective_author = resolve_default_author(article_authors, requested_author_id or config.default_author_id)
    if effective_author:
        payload["author_id"] = effective_author.get("id", "")
        payload["default_author_name"] = effective_author.get("name", "")
        payload["default_author_profile"] = author_profile_for_renderer(effective_author)
    # Voice: the founder's saved article voice, with a digest Content Factory can cache on.
    article_voice = article_voice_for_dispatch(config.pillar_strategy)
    if article_voice:
        payload["article_voice"] = article_voice
    if request_hash:
        payload["mcp_request_hash"] = request_hash
    if _request_value(command.data, "image_source", default=None) == "stock":
        # Started from an AI app that forbids AI images (Claude): stock photos only.
        payload["image_source"] = "stock"
    charged_user, _charge_ledger, article_request, billing_error = _charge_roo_points_for_article(
        command, context=context, payload=payload)
    if billing_error is not None:
        return billing_error
    logger.info(
        "vibe_marketing_article_selection domain=%s topic_candidate_id=%s title=%s keyword=%s source_run_id=%s",
        context.organization.domain,
        payload.get("topic_candidate_id") or "custom",
        topic,
        payload["target_keyword"],
        source_run_id or "",
    )
    run = _queue_content_factory_run(
        endpoint="article",
        workflow="article_generation",
        context=context,
        config=config,
        payload=payload,
        billing_refund_context={
            "charged_user": charged_user,
            "article_request": article_request,
            "reason": "Vibe Marketing article queue did not start.",
        },
    )
    if run.status not in FAILED_RUN_STATUSES:
        _mark_keyword_in_progress(context.organization, payload["target_keyword"])
    return Response({"run_id": run.run_id, "runId": run.run_id, "status": run.status}, status=status.HTTP_202_ACCEPTED)


class VibeMarketingArticleView(APIView):
    """Start an article. It is written without the website, whatever state that is in."""

    def post(self, request):
        from founder_articles.runs import start
        return start(request)


class VibeMarketingRunView(APIView):
    def get(self, request, run_id):
        started_at = time.perf_counter()
        requested_view = str(request.query_params.get("view") or "").strip().lower()
        view = "status" if requested_view == "status" else "full"
        context, error_response = _resolve_context_or_response(request, require_domain=False)
        if error_response:
            return error_response
        run = ContentFactoryRun.objects.prefetch_related("steps").filter(run_id=run_id).first()
        if run is None:
            # A provisional run polled by its dispatch token may have been bound
            # to the real remote run_id since the client last heard from us —
            # the token stays resolvable via the recorded client_request_id.
            run = (
                ContentFactoryRun.objects.prefetch_related("steps")
                .filter(run_request__client_request_id=run_id)
                .order_by("-id")
                .first()
            )
        if run is None:
            # An explicit, stable "gone" that the apps can branch on, instead of a bare 404.
            return Response(
                {"detail": "Run not found.", "code": "run_not_found", "runId": run_id, "gone": True},
                status=status.HTTP_404_NOT_FOUND,
            )
        if not _run_belongs_to_context(run, context):
            return Response({"detail": "Run not found."}, status=status.HTTP_404_NOT_FOUND)
        if requested_view == 'route':
            from .founder_journey import is_hidden_run
            if is_hidden_run(run):
                return Response({'detail': 'Run not found.'}, status=status.HTTP_404_NOT_FOUND)
            return Response({'contractVersion': 2, 'companyId': str(context.company.pk),
                'requestedRunId': run_id, 'runId': run.run_id,
                'kind': 'article' if run.workflow in ARTICLE_WORKFLOWS else 'advanced'})
        if not is_living(run):
            return _timed_vibe_response(_serialize_run(run, context=context, mode=view),
                started_at=started_at, metric_name="vibe_run", view=view)
        if _run_pending_remote_dispatch(run):
            resolved = _resolve_dispatch_token_run(run)
            if resolved is not None:
                run = ContentFactoryRun.objects.prefetch_related("steps").get(pk=resolved.pk)
        from founder_articles import runs as saved_articles
        shown, article = saved_articles.shown(run, someone_waits=True)
        if shown is not run:
            # The draft is written, so there is nothing left to ask the writer about this run.
            return _timed_vibe_response(
                {**_serialize_run(shown, context=context, mode=view), **saved_articles.told(shown, article)},
                started_at=started_at, metric_name="vibe_run", view=view)
        # While the local id is still the dispatch token, not a remote run id, a look at
        # the worker would 404 and clobber the pending verdict. The key lookup above
        # resolves it on each poll.
        remote_data = {} if _run_pending_remote_dispatch(run) else _call_content_factory_run_status(run.run_id, workflow=run.workflow)
        if _is_status_poll_unavailable_payload(remote_data):
            if run.workflow == "startup_autofill":
                run = _resolve_startup_autofill_status_poll_unavailable(run, remote_data)
            logger.warning(
                "content_factory_status_poll_preserved_local_state run_id=%s workflow=%s status=%s error=%s",
                run.run_id,
                run.workflow,
                run.status,
                public_run_payload(remote_data.get("error"), diagnostic=True),
            )
        elif remote_data:
            max_attempts = 3 if connection.vendor == "sqlite" else 1
            for attempt in range(max_attempts):
                try:
                    run = _sync_local_run_from_remote(run, remote_data)
                    break
                except OperationalError as exc:
                    if not _is_retryable_sqlite_lock(exc) or attempt == max_attempts - 1:
                        raise
                    time.sleep(0.15 * (attempt + 1))
            if run.workflow in BASELINE_WORKFLOWS and run.status == ContentFactoryRunStatus.COMPLETED:
                _persist_baseline_snapshot_from_payload(organization=context.organization, run=run)
            run = ContentFactoryRun.objects.prefetch_related("steps").get(pk=run.pk)
        from .island_research import refund_empty_or_failed_research
        refund_empty_or_failed_research(run)
        _release_failed_article_keyword(context.organization, run)
        if run.workflow == "startup_autofill":
            # P1.5 (IF-P1-07): a terminal first-profile run fills the profile
            # once. No-op unless the flag is on.
            from content_factory.startup_first_profile import apply_on_poll
            apply_on_poll(run)
        # The writer may have said just now that it is finished.
        run, article = saved_articles.shown(run, someone_waits=True)
        payload = {**_serialize_run(run, context=context, mode=view), **saved_articles.told(run, article)}
        if (run.run_request or {}).get("island_research_brief") and _run_pending_remote_dispatch(run):
            payload["status"] = "queued"
        return _timed_vibe_response(payload, started_at=started_at, metric_name="vibe_run", view=view)


def cancel_run(*, user, context, run, data):
    """Stop a run for its founder. With ``cancelGroup`` its draft goes, with every other try at the same topic."""
    if not is_living(run):
        from .older_pages import update_the_app
        return update_the_app()
    payload = dict(data or {})
    payload.setdefault("request_source", CONTENT_FACTORY_REQUEST_SOURCE)
    payload.setdefault("slack_user_id", founder_actor_id_for_user(user))
    from .island_research_cancel import cancel_island_research, is_island_research_run
    if is_island_research_run(run):
        return cancel_island_research(run=run, context=context, payload=payload)
    if run.workflow not in ARTICLE_WORKFLOWS:
        return Response({"detail": "Only article runs can be cancelled from this action."}, status=status.HTTP_400_BAD_REQUEST)
    if bool(payload.get("cancel_group") or payload.get("cancelGroup")):
        return _delete_draft(context=context, run=run, payload=payload)
    payload.update(cancellation_request_fields("owner_cancelled", "owner"))
    remote_data = _call_content_factory_run_action(run_id=run.run_id, action="cancel", payload=payload, workflow=run.workflow)
    if int(remote_data.get("content_factory_status_code") or 0) == 409 or _article_cancel_receipt_conflict(run, remote_data):
        detail = remote_data.get("error") or "Content Factory rejected cancellation for this run."
        return Response(public_run_payload({"detail": detail}), status=status.HTTP_409_CONFLICT)
    try:
        _cancel_local_article_run(run=run, organization=context.organization, remote_data=remote_data,
            cancellation_reason="owner_cancelled", cancelled_by="owner")
    except (ValueError, TypeError):
        return Response({"detail": "The cancellation receipt no longer matches this article."}, status=409)
    run = ContentFactoryRun.objects.prefetch_related("steps").get(pk=run.pk)
    return Response(_serialize_run(run, context=context), status=status.HTTP_202_ACCEPTED)


def _delete_draft(*, context, run, payload):
    """The founder deleted a draft card: a kept article on its own, else the pressed run and every sibling still going.

    Delivered, failed and earlier-stopped siblings keep their outcome; they are only hidden from the drafts list.
    """
    from founder_articles import deletion
    from founder_articles.runs import article_of

    kept = article_of(run)
    if kept is not None:
        try:
            deletion.delete(kept)
        except deletion.NotPossible as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        run = ContentFactoryRun.objects.prefetch_related("steps").get(pk=run.pk)
        return Response({**_serialize_run(run, context=context), "cancelledRunIds": [run.run_id],
                         "protectedRunIds": []}, status=status.HTTP_202_ACCEPTED)
    group = _article_draft_group_members(run, context.organization)
    members = [member for member in group
        if member.pk == run.pk or member.status not in DRAFT_DELETE_KEEPS_STATUSES]
    payload.update(cancellation_request_fields("draft_deleted", "owner"))
    cancelled_ids = []
    protected_ids = []
    for member in members:
        member_remote = _call_content_factory_run_action(run_id=member.run_id, action="cancel", payload=payload,
            workflow=member.workflow)
        if int(member_remote.get("content_factory_status_code") or 0) == 409 or _article_cancel_receipt_conflict(member, member_remote):
            protected_ids.append(member.run_id)
            continue
        try:
            _cancel_local_article_run(run=member, organization=context.organization, remote_data=member_remote,
                cancellation_reason="draft_deleted", cancelled_by="owner")
        except (ValueError, TypeError):
            protected_ids.append(member.run_id)
            continue
        cancelled_ids.append(member.run_id)
    if run.run_id in cancelled_ids:
        hidden_at = timezone.now()
        for sibling in group:
            if sibling not in members:
                _hide_kept_draft_sibling(sibling, now=hidden_at)
    if not cancelled_ids and protected_ids:
        return Response({"detail": "Content Factory is still finishing this draft. Try deleting it again in a moment."},
                        status=status.HTTP_409_CONFLICT)
    run = ContentFactoryRun.objects.prefetch_related("steps").get(pk=run.pk)
    return Response({**_serialize_run(run, context=context), "cancelledRunIds": cancelled_ids,
                     "protectedRunIds": protected_ids}, status=status.HTTP_202_ACCEPTED)


class VibeMarketingRunCancelView(APIView):
    """Stop a run, or delete a draft."""

    def post(self, request, run_id):
        context, error_response = _resolve_context_or_response(request, require_domain=False)
        if error_response:
            return error_response
        try:
            run = get_object_or_404(ContentFactoryRun, run_id=run_id)
        except Http404:
            # An order goes by its own name until the writer has given it one. The page of a founder who presses Stop
            # may still know it by the first.
            run = ContentFactoryRun.objects.filter(run_request__client_request_id=run_id).order_by("-id").first()
            if run is None:
                raise
        if not _run_belongs_to_context(run, context):
            return Response({"detail": "Run not found."}, status=status.HTTP_404_NOT_FOUND)
        return cancel_run(user=request.user, context=context, run=run, data=request.data)
