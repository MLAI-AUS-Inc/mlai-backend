import calendar
import logging
import mimetypes
import os
import urllib.parse
from datetime import date, timedelta
from functools import wraps
from pathlib import Path
from typing import Optional
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from rest_framework import permissions, status
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import APIView

from vibe_raising.pulse_run_reads import read_run_status
from startup_updates.run_projection import RunJSONProjection
from core.firebase_utils import (
    create_signed_read_url,
    create_signed_upload_url,
    delete_storage_object,
    download_storage_object_bytes,
    finalize_private_uploaded_storage_object,
    finalize_uploaded_storage_object,
    upload_file_to_storage,
)
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus, ContentFactoryStepStatus
from integrations.models import (
    ExternalServiceConnection,
    ExternalServiceConnectionStatus,
    ExternalServiceProvider,
)
from startup_updates.models import (
    MonthlyUpdateDraft,
    MonthlyUpdateDraftStatus,
    StartupManualDocument,
    StartupProfile,
    UserStartupBinding,
)
from startup_updates.manual_documents import parse_manual_document
from startup_updates.metric_catalog import (
    STARTUP_UPDATE_METRIC_LABELS,
    startup_update_metric_key,
    startup_update_metric_label,
)
from integrations.services.external_connectors import (
    _ACTIVE_ORG,
    _scope_org,
    ConnectorOAuthError,
    ConnectorReconnectRequired,
    ConnectorTemporarilyUnavailable,
    ConnectorRateLimitError,
    active_google_connection,
    active_organization_for_user,
    google_connection_for_org,
    ensure_linear_connection_authorized,
    mark_sources_sync_requested,
    refresh_linear_activity_selections,
)
from integrations.services.gmail_scopes import (
    gmail_scope_status_payload,
    has_gmail_read_scope,
)
from startup_updates.services import (
    DEFAULT_BACKFILL_MONTHS,
    MANUAL_DOCUMENTS_SOURCE,
    OPEN_RUN_STATUSES,
    RUN_STEP_ORDER,
    STARTUP_UPDATE_WORKFLOW,
    bind_user_to_startup,
    coerce_startup_update_sources_for_gmail_scope,
    cancel_startup_update_run,
    create_startup_update_run,
    get_default_binding_for_domain,
    get_latest_startup_update_run,
    get_open_startup_update_run,
    get_startup_update_run_target_month,
    gmail_required_for_sources,
    build_startup_update_target_windows,
    merge_luma_metrics_into_structured_memo,
    merge_xero_metrics_into_structured_memo,
    merge_source_warnings,
    normalize_startup_update_input_sources,
    parse_startup_update_target_month,
    publish_xero_metric_observations,
    record_valley_dispatch_result,
    resolve_or_create_profile,
    refresh_startup_update_run_source_context,
    set_startup_update_run_target_month,
    startup_update_run_input_sources,
    startup_update_run_matches_target_month,
    startup_update_request_target_month,
    sync_startup_profile_from_company,
)
from founder_tools import membership
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from founder_tools.services import (
    CompanyDomainChangeBlocked,
    CompanyDomainClaimedError,
    DomainOwnershipError,
    DuplicateCompanyDomainError,
    apply_company_domain_change,
    assert_company_domain_available,
    domain_is_available_to,
    ensure_company_organization,
    queue_domain_claim_alert,
    set_active_company,
    user_may_use_organization,
)
from vibe_raising.registration import (
    attempt_company_verification,
    set_unverified_company_abn,
)
from vibe_raising.audience_visibility import (
    normalize_audience_visibility,
    monthly_update_visibility,
)
from integrations.services.valley_harness import cancel_valley_run, notify_valley_run_created
from integrations.utils import normalize_domain
from .metric_history import build_metric_history
from .transaction_retry import run_in_retryable_transaction
from .serializers import (
    VibeRaisingActiveCompanySerializer,
    VibeRaisingCompanySerializer,
    VibeRaisingCompanyUpsertSerializer,
    VibeRaisingMonthlyUpdateUpsertSerializer,
    VibeRaisingProfileSerializer,
    VibeRaisingProfileUpsertSerializer,
    normalize_vibe_raising_display_config,
)


logger = logging.getLogger(__name__)

QUEUED_REDISPATCH_AFTER = timedelta(seconds=30)
VALLEY_META_KEY = "_valley_meta"
MAX_VIBE_RAISING_VIDEO_SIZE_BYTES = 250 * 1024 * 1024
MAX_VIBE_RAISING_MANUAL_DOCUMENT_SIZE_BYTES = 25 * 1024 * 1024
VIBE_RAISING_SIGNED_UPLOAD_TTL = timedelta(minutes=15)
VIBE_RAISING_SIGNED_READ_TTL = timedelta(minutes=5)
VIBE_RAISING_VIDEO_EXTENSION_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4v": "video/x-m4v",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".3gp": "video/3gpp",
    ".3g2": "video/3gpp2",
    ".ogv": "video/ogg",
    ".mkv": "video/x-matroska",
}
VIBE_RAISING_VIDEO_CONTENT_TYPES = set(VIBE_RAISING_VIDEO_EXTENSION_CONTENT_TYPES.values()) | {"video/mp4"}
VIBE_RAISING_MANUAL_DOCUMENT_EXTENSION_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xlsm": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".html": "text/html",
    ".htm": "text/html",
    ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
}
VIBE_RAISING_MANUAL_DOCUMENT_CONTENT_TYPES = set(VIBE_RAISING_MANUAL_DOCUMENT_EXTENSION_CONTENT_TYPES.values()) | {
    "application/vnd.ms-excel",
    "text/plain",
}
EMAIL_DRAFT_DISPLAY_STAGES = {
    "profile_resolution": "Preparing company context",
    "gmail_backfill": "Scanning recent Gmail messages",
    "relevance_classification": "Finding investor-relevant updates",
    "thread_hydration": "Pulling full thread context",
    "event_extraction": "Extracting metrics and highlights",
    "slack_backfill": "Scanning selected Slack channels",
    "slack_relevance_classification": "Filtering Slack highlights",
    "slack_event_extraction": "Extracting Slack highlights",
    "timeline_merge": "Building timeline",
    "draft_generation": "Drafting monthly updates",
    "groundedness_review": "Final review",
}
VIBE_RAISING_INPUT_SOURCE_KEYS = {
    "gmail",
    "stripe",
    "humanitix",
    "xero",
    "bank_feed",
    "notion",
    "google_drive",
    "slack",
    "linear",
    "luma",
    MANUAL_DOCUMENTS_SOURCE,
}
XERO_DRAFT_SYNC_STALE_AFTER = timedelta(minutes=15)


def _connector_oauth_guarded(callback):
    """Return the established connector-auth response for a revoked source."""

    @wraps(callback)
    def wrapped(*args, **kwargs):
        try:
            return callback(*args, **kwargs)
        except ConnectorReconnectRequired as exc:
            # Run creation rolled back; its credential error must survive that
            # rollback. This never replaces a newer OAuth callback's credentials.
            exc.persist()
            return Response(
                {"detail": str(exc), "code": "startup_update_sources_unavailable",
                 "unavailableSources": [exc.provider]},
                status=status.HTTP_409_CONFLICT,
            )
        except ConnectorTemporarilyUnavailable as exc:
            return Response(
                {"detail": str(exc), "code": "startup_update_source_unavailable",
                 "unavailableSources": [exc.provider]},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ConnectorRateLimitError as exc:
            return Response(
                {"detail": "A selected source is busy. Try again shortly, or remove it from this update.",
                 "code": "startup_update_source_rate_limited"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={"Retry-After": str(exc.retry_after_seconds)},
            )
        except ConnectorOAuthError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_401_UNAUTHORIZED,
            )

    return wrapped


def _sync_selected_connector_sources_for_draft(user, input_sources: list[str], *, organization=_ACTIVE_ORG, automatic_scope=False) -> dict[str, list[str]]:
    warnings: dict[str, list[str]] = {}
    selected = set(input_sources or [])
    organization = _scope_org(user, organization)
    provider_labels = {
        ExternalServiceProvider.XERO: "Xero",
        ExternalServiceProvider.LINEAR: "Linear",
        ExternalServiceProvider.LUMA: "Luma",
    }
    for provider, label in provider_labels.items():
        if provider not in selected:
            continue
        connection_qs = ExternalServiceConnection.objects.filter(
            user=user,
            provider=provider,
        ).exclude(status=ExternalServiceConnectionStatus.DISCONNECTED)
        from integrations.services.source_accounts import report_connection
        connection_qs = connection_qs.filter(organization=organization)
        connection = report_connection(connection_qs, user=user, organization=organization, provider=provider)
        if not connection:
            warnings[provider] = [
                f"{label} was selected but no active {label} connection is available."
            ]
            continue

        # Starting a draft is a browser-facing request and must return quickly.
        # Refresh Linear's lightweight recent-activity selection here, then let
        # Valley backfill the selected projects page-by-page. Luma drafting uses
        # the latest cached monthly snapshot. A full inline refresh of either
        # connector can make dozens of upstream requests and cause the browser
        # connection to close before the run is even created.
        if provider == ExternalServiceProvider.LINEAR:
            if automatic_scope:
                ensure_linear_connection_authorized(connection)
                continue  # The run discovers its own catalog without changing manual selections.
            try:
                refresh_linear_activity_selections(connection)
            except (ConnectorReconnectRequired, ConnectorTemporarilyUnavailable, ConnectorRateLimitError):
                raise
            except Exception as exc:
                logger.exception(
                    "Unable to refresh Linear activity scope before monthly update draft",
                    extra={"user_id": user.id, "provider": provider},
                )
                warnings[provider] = [
                    str(exc) or "Linear activity scope could not be refreshed before draft generation."
                ]
            continue

        if provider != ExternalServiceProvider.XERO:
            continue

        last_synced_at = connection.last_synced_at
        should_sync = (
            connection.status != ExternalServiceConnectionStatus.CONNECTED
            or last_synced_at is None
            or timezone.now() - last_synced_at > XERO_DRAFT_SYNC_STALE_AFTER
        )
        if not should_sync:
            continue

        try:
            payload = mark_sources_sync_requested(
                user,
                [provider],
                financial_only=True,
                organization=organization,
                connection_ids=[connection.pk],
            )
        except Exception as exc:
            logger.exception(
                "Unable to prepare connected source before monthly update draft",
                extra={"user_id": user.id, "provider": provider},
            )
            warnings[provider] = [
                str(exc) or f"{label} sync failed before draft generation."
            ]
            continue

        sync_errors = [
            str(item.get("error") or item.get("warning") or "").strip()
            for item in payload.get("syncRuns", []) or payload.get("sync_runs", [])
            if str(item.get("status") or "").lower() == "error"
        ]
        if payload.get("status") == "error" or sync_errors:
            warnings[provider] = [item for item in sync_errors if item] or [
                f"{label} sync failed before draft generation."
            ]
    return warnings


def _monthly_update_drafts_cover_input_sources(
    organization: Organization,
    input_sources: list[str],
    *,
    target_month: Optional[date] = None,
) -> bool:
    if MANUAL_DOCUMENTS_SOURCE in set(normalize_startup_update_input_sources(input_sources)):
        return False

    draft_queryset = organization.monthly_update_drafts.monthly_slots().select_related("run")
    if target_month is not None:
        draft_queryset = draft_queryset.filter(month=target_month)
    draft = draft_queryset.order_by("-month", "-updated_at").first()
    if draft is None:
        return False

    requested_sources = set(normalize_startup_update_input_sources(input_sources))
    if draft.run is None:
        return requested_sources == {"gmail"}

    run_request = draft.run.run_request or {}
    draft_sources = set(normalize_startup_update_input_sources(run_request.get("input_sources")))
    return requested_sources.issubset(draft_sources)


def _month_start(value: date) -> date:
    return date(value.year, value.month, 1)


def _previous_month_start(month: date) -> date:
    if month.month == 1:
        return date(month.year - 1, 12, 1)
    return date(month.year, month.month - 1, 1)


def _refresh_reusable_xero_metrics_for_drafts(
    *,
    organization: Organization,
    input_sources: list[str],
    source_warnings: dict[str, list[str]],
    target_month: Optional[date] = None,
) -> None:
    selected = set(normalize_startup_update_input_sources(input_sources))
    if ExternalServiceProvider.XERO not in selected:
        return

    windows = build_startup_update_target_windows(target_month)
    try:
        summary = publish_xero_metric_observations(
            organization=organization,
            run=None,
            start_date=windows["financial_start_date"],
            end_date=windows["financial_end_date"],
        )
    except Exception as exc:
        logger.exception(
            "Unable to refresh Xero metrics for reusable monthly update drafts",
            extra={"organization_id": organization.id},
        )
        source_warnings.setdefault(ExternalServiceProvider.XERO, []).append(
            str(exc) or "Xero metrics could not be refreshed before loading existing drafts."
        )
        return

    for warning in summary.get("warnings", []) or []:
        text = str(warning or "").strip()
        if text:
            source_warnings.setdefault(ExternalServiceProvider.XERO, []).append(text)


def _get_profile_or_404(user):
    return get_object_or_404(
        VibeRaisingProfile.objects.select_related("active_company").prefetch_related("companies"),
        user=user,
    )


def _get_founder_profile_or_response(user):
    profile = _get_profile_or_404(user)
    if profile.role != VibeRaisingProfile.ROLE_FOUNDER:
        return None, Response(
            {"detail": "Only founders can access this endpoint."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return profile, None


def _get_active_company(profile):
    companies = membership.companies_for_user(profile.user)
    company = companies.filter(pk=profile.active_company_id).first() or companies.first()
    if company:
        ensure_company_organization(company)
    return company


def _serialize_company_summary(company):
    if not company:
        return None

    return {
        "id": str(company.id),
        "name": company.name,
        "domain": company.domain,
        "abn": company.abn,
        "registered": company.registered,
    }


def _serialize_binding_summary(binding):
    if not binding:
        return None

    return {
        "id": binding.id,
        "organizationId": binding.organization_id,
        "organizationDomain": binding.organization.domain,
        "googleConnectionId": binding.google_connection_id,
        "isDefaultForGmail": binding.is_default_for_gmail,
    }


def _run_failure_message(run) -> str:
    """One founder-safe sentence; the raw worker error stays on the run and in logs."""
    from startup_updates.founder_messages import founder_failure_message
    from startup_updates.failure_kinds import founder_message
    fallback = "Draft generation failed. Please try again."
    if run is None:
        return fallback
    if (message := founder_message(run)) is not None:
        return message
    error_text = str(run.error or "").strip()
    if error_text:
        return founder_failure_message(error_text)
    for step in run.steps.filter(status=ContentFactoryStepStatus.FAILED).only("error").order_by("display_order", "id"):
        if str(step.error or "").strip():
            return founder_failure_message(step.error)
    return fallback


def _skipped_source_warning_texts(run):
    """Tools left out of a run, as the legacy {provider: [text]} warning map."""
    from startup_updates.preflight import run_skipped_sources
    return {provider: [entry["message"]] for provider, entry in
        run_skipped_sources(run.run_request, run.result).items() if entry.get("message")}


def _serialize_run_summary(run, *, progress_only=False):
    if not run:
        return None
    from startup_updates.execution import blocked_by_checkpoint_size

    target_month = get_startup_update_run_target_month(run)

    step_states = {}
    steps = run.steps.order_by("display_order", "id")
    if progress_only:
        steps = steps.defer("artifacts")
    for step in steps:
        step_states[step.step_key] = {
            "name": step.step_key,
            "required": step.required,
            "status": step.status,
            "attempts": step.attempts,
            "message": step.message or None,
            "startedAt": step.started_at.isoformat() if step.started_at else None,
            "completedAt": step.completed_at.isoformat() if step.completed_at else None,
            "error": step.error or None,
            **({} if progress_only else {"artifacts": step.artifacts or []}),
        }

    return {
        "runId": run.run_id,
        "workflow": run.workflow,
        "domain": run.domain,
        "status": ContentFactoryRunStatus.FAILED if blocked_by_checkpoint_size(run) else run.status,
        "currentStep": run.current_step,
        "stepOrder": run.step_order or [],
        "stepStates": step_states,
        "targetMonth": target_month.isoformat() if target_month else None,
        "inputSources": startup_update_run_input_sources(run),
        "sourceChecks": ((run.result or {}).get("source_preflight") or {}).get("checks", []),
        "sourceWarnings": merge_source_warnings(
            {key: value.get("warnings", []) for key, value in ((run.run_request or {}).get("external_context") or {}).items() if isinstance(value, dict)},
            (run.result or {}).get("source_warnings") or {},
            _skipped_source_warning_texts(run),
        ),
        "createdAt": run.created_at.isoformat(),
        "updatedAt": run.updated_at.isoformat(),
    }


def _frontend_base_url():
    for setting_name in ("VIBE_RAISING_URL", "DEFAULT_FRONTEND_URL"):
        value = str(getattr(settings, setting_name, "") or "").strip()
        if value:
            return value.rstrip("/")

    return "http://localhost:5173"


def _build_vibe_raising_frontend_next(path_or_url):
    frontend_base = _frontend_base_url()
    default_next = f"{frontend_base}/vibe-raising/create-update?email_draft=1"
    raw_next = str(path_or_url or "").strip()
    if not raw_next:
        return default_next

    parsed = urllib.parse.urlparse(raw_next)
    if parsed.scheme or parsed.netloc:
        allowed_base = urllib.parse.urlparse(frontend_base)
        if parsed.scheme != allowed_base.scheme or parsed.netloc != allowed_base.netloc:
            return default_next
        candidate = urllib.parse.urlunparse(("", "", parsed.path, "", parsed.query, ""))
    else:
        candidate = raw_next

    if not (
        candidate.startswith("/vibe-raising/connect-data")
        or candidate.startswith("/vibe-raising/create-update")
    ):
        return default_next

    return f"{frontend_base}{candidate}"


def _build_google_oauth_url(request):
    next_url = _build_vibe_raising_frontend_next(request.query_params.get("next"))
    connect_url = request.build_absolute_uri(reverse("google_connect"))
    return f"{connect_url}?{urllib.parse.urlencode({'next': next_url})}"


def _should_dispatch_existing_run(run) -> bool:
    if not bool(run) or run.status != ContentFactoryRunStatus.QUEUED:
        return False
    if _get_run_meta(run).get("dispatch_status") == "failed":
        return True
    return bool(run.updated_at) and run.updated_at <= timezone.now() - QUEUED_REDISPATCH_AFTER


def _valley_dispatch_failure_payload(run, dispatch_result) -> dict:
    from integrations.services.valley_harness import VALLEY_WORKER_UNAVAILABLE_MESSAGE
    worker_unavailable = getattr(dispatch_result, "failure_kind", "") == "worker_unavailable"
    return {
        "run_id": run.run_id,
        "runId": run.run_id,
        "error": "valley_dispatch_failed",
        "retryable": True,
        "message": VALLEY_WORKER_UNAVAILABLE_MESSAGE if worker_unavailable else "Your update is saved, but MLAI could not start drafting it. Please try again shortly.",
        "valleyDispatch": {
            "status": "failed",
            "failureKind": str(getattr(dispatch_result, "failure_kind", "") or "unknown"),
            "statusCode": getattr(dispatch_result, "status_code", None),
            "detail": str(getattr(dispatch_result, "detail", "") or "")[:300],
        },
    }


def _dispatch_run_to_valley(run):
    dispatch_result = notify_valley_run_created(run.run_id)
    record_valley_dispatch_result(run, dispatch_result)
    return dispatch_result


def _queued_valley_warning(run):
    """Distinguish a waiting job from source processing without changing run state."""
    if run is None or run.status != ContentFactoryRunStatus.QUEUED:
        return None
    meta = _get_run_meta(run)
    if meta.get("dispatch_status") == "failed":
        if meta.get("last_dispatch_error_kind") == "worker_unavailable":
            from integrations.services.valley_harness import VALLEY_WORKER_UNAVAILABLE_MESSAGE
            return VALLEY_WORKER_UNAVAILABLE_MESSAGE
        return "Your update is saved, but MLAI could not start drafting it. Please try again shortly."
    if run.updated_at and run.updated_at <= timezone.now() - QUEUED_REDISPATCH_AFTER:
        return "Your update is saved and waiting to start. MLAI has not started reading your tools yet."
    return None


def _requested_target_month_from_request(request, profile=None) -> date:
    raw_value = request.data.get("target_month") or request.data.get("targetMonth")
    if raw_value in (None, ""):
        from startup_updates.services import default_startup_update_target_month, founder_timezone_name
        return default_startup_update_target_month(timezone_name=founder_timezone_name(profile))
    return parse_startup_update_target_month(raw_value)


def _target_month_conflict_payload(*, requested_target_month: date, active_run) -> dict:
    active_target_month = get_startup_update_run_target_month(active_run)
    active_label = active_target_month.strftime("%B %Y") if active_target_month else "another month"
    requested_label = requested_target_month.strftime("%B %Y")
    return {
        "targetMonthConflict": True,
        "target_month_conflict": True,
        "requestedTargetMonth": requested_target_month.isoformat(),
        "requested_target_month": requested_target_month.isoformat(),
        "activeTargetMonth": active_target_month.isoformat() if active_target_month else None,
        "active_target_month": active_target_month.isoformat() if active_target_month else None,
        "error": f"{active_label} is already generating. Finish or cancel it before generating {requested_label}.",
    }


def _normalize_text_list(value):
    if value is None:
        return []

    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []

    if isinstance(value, dict):
        candidate = (
            value.get("text")
            or value.get("value")
            or value.get("title")
            or value.get("label")
            or ""
        )
        text = str(candidate).strip()
        return [text] if text else []

    if isinstance(value, (list, tuple)):
        items = []
        for item in value:
            items.extend(_normalize_text_list(item))
        return items

    text = str(value).strip()
    return [text] if text else []


def _normalize_input_source_list(value):
    if value is None:
        return []

    if isinstance(value, str):
        raw_items = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw_items = value
    else:
        return []

    normalized = []
    seen = set()
    for item in raw_items:
        key = str(item or "").strip().lower().replace("-", "_")
        if key in VIBE_RAISING_INPUT_SOURCE_KEYS and key not in seen:
            seen.add(key)
            normalized.append(key)
    return normalized


def _get_requested_input_sources(request):
    from startup_updates.preflight import selected_sources
    if "inputSources" in request.data:
        raw = request.data["inputSources"]
    elif "input_sources" in request.data:
        raw = request.data["input_sources"]
    else:
        raw = ["gmail"]  # Compatibility for pre-selection legacy clients only.
    return selected_sources(raw, manual=bool(_get_requested_manual_document_ids(request)
        or _get_requested_manual_summary(request)))


def _get_requested_manual_document_ids(request):
    raw_items = request.data.get("manualDocumentIds")
    if raw_items is None:
        raw_items = request.data.get("manual_document_ids")
    if raw_items is None:
        return []
    if isinstance(raw_items, str):
        raw_items = [item.strip() for item in raw_items.split(",")]
    if not isinstance(raw_items, (list, tuple)):
        return []

    normalized = []
    seen = set()
    for item in raw_items:
        value = str(item or "").strip()
        if value and value not in seen:
            seen.add(value)
            normalized.append(value)
    return normalized


def _get_requested_manual_summary(request):
    return str(request.data.get("manualSummary") or request.data.get("manual_summary") or "").strip()


def _include_manual_source_if_needed(input_sources, *, manual_document_ids, manual_summary):
    selected = list(input_sources or [])
    if (manual_document_ids or manual_summary) and MANUAL_DOCUMENTS_SOURCE not in selected:
        selected.append(MANUAL_DOCUMENTS_SOURCE)
    return normalize_startup_update_input_sources(selected)


def _resolve_manual_documents_for_request(*, user, organization, company, document_ids):
    if not document_ids:
        return []

    documents_by_id = {
        str(document.id): document
        for document in StartupManualDocument.objects.select_related("company", "company__profile")
        .filter(organization=organization, company=company, id__in=document_ids)
    }
    documents = []
    missing_ids = []
    for document_id in document_ids:
        document = documents_by_id.get(str(document_id))
        if document is None or not _manual_document_access_allowed(user, document, active_company=company):
            missing_ids.append(str(document_id))
            continue
        documents.append(document)

    if missing_ids:
        raise ValueError("One or more manual documents were not found for this startup.")
    return documents


def _join_text_items(value):
    items = _normalize_text_list(value)
    if not items:
        return ""

    text = ". ".join(item.rstrip(". ") for item in items if item.strip())
    text = text.strip()
    if text and text[-1].isalnum():
        text += "."
    return text


def _join_text_items_with_newlines(value):
    items = _normalize_text_list(value)
    return "\n".join(item.strip() for item in items if item.strip())


def _join_named_sections(structured_memo, sections):
    lines = []
    for label, key in sections:
        for item in _normalize_text_list((structured_memo or {}).get(key)):
            prefix = f"{label}: " if label else ""
            lines.append(f"{prefix}{item}")
    return "\n".join(lines)


# Sections merged into the single "What moved the business forward?" field. Labels are
# intentionally blank so points render without a category prefix and read as one
# continuous, founder-voiced list rather than a categorized report.
_HIGHLIGHT_SECTIONS = [
    ("", "financial_performance"),
    ("", "highlights"),
    ("", "operations"),
]


def _normalize_metric_value(value):
    if value is None:
        return None

    text = str(value).strip()
    return text or None


def _metric_key_from_label(label):
    return startup_update_metric_key(label)


MANUAL_METRIC_LABELS = STARTUP_UPDATE_METRIC_LABELS


def _extract_metrics(structured_memo):
    metrics = {}
    snapshot = (structured_memo or {}).get("kpi_snapshot") or []
    for item in snapshot:
        if not isinstance(item, dict):
            continue

        metric_key = startup_update_metric_key(item.get("metric_key")) or _metric_key_from_label(
            item.get("label") or item.get("name") or item.get("metric_name")
        )
        if not metric_key:
            continue

        metric_value = _normalize_metric_value(
            item.get("value")
            or item.get("value_text")
            or item.get("value_number")
        )
        if metric_value:
            metrics[metric_key] = metric_value

    return metrics


DEFAULT_SNIPPET_METRIC_COUNT = 4


def _extract_display_config(structured_memo):
    """Resolve the snippet/full metric display config for an update.

    Always returns a concrete camelCase config: legacy memos without one get
    a default of all valued metrics on the full view and the first few (in
    catalog order) on the snippet.
    """
    raw = (structured_memo or {}).get("display_config")
    if not isinstance(raw, dict):
        raw = (structured_memo or {}).get("displayConfig")
    normalized = normalize_vibe_raising_display_config(raw)

    if normalized is None or (
        "cover_image" in normalized
        and not any(key in raw for key in ("snippetMetricKeys", "snippet_metric_keys", "fullMetricKeys", "full_metric_keys"))
    ):
        valued_keys = set(_extract_metrics(structured_memo))
        ordered = [key for key in MANUAL_METRIC_LABELS if key in valued_keys]
        normalized = {
            **(normalized or {}),
            "snippet_metric_keys": ordered[:DEFAULT_SNIPPET_METRIC_COUNT],
            "full_metric_keys": ordered,
        }

    result = {
        "snippetMetricKeys": normalized["snippet_metric_keys"],
        "fullMetricKeys": normalized["full_metric_keys"],
    }
    if "cover_image" in normalized:
        result["coverImage"] = normalized["cover_image"]
    return result


def _extract_metric_suggestions(structured_memo):
    suggestions = []
    raw_suggestions = (
        (structured_memo or {}).get("metric_suggestions")
        or (structured_memo or {}).get("metricSuggestions")
        or []
    )
    for item in raw_suggestions:
        if not isinstance(item, dict):
            continue
        metric_key = startup_update_metric_key(item.get("metric_key") or item.get("metricKey")) or _metric_key_from_label(
            item.get("label") or item.get("name") or item.get("metric_name")
        )
        if not metric_key:
            continue
        suggestions.append(
            {
                "metricKey": metric_key,
                "label": str(item.get("label") or startup_update_metric_label(metric_key)).strip()
                or startup_update_metric_label(metric_key),
                "reason": str(item.get("reason") or "").strip(),
            }
        )
    return suggestions


def _structured_memo_section_text(structured_memo, key):
    return _join_text_items_with_newlines((structured_memo or {}).get(key))


def _structured_memo_manual_documents(structured_memo):
    documents = (structured_memo or {}).get("manual_documents") or (structured_memo or {}).get("manualDocuments") or []
    return documents if isinstance(documents, list) else []


def _structured_memo_financial_snapshot(structured_memo):
    snapshot = (structured_memo or {}).get("financial_snapshot") or (structured_memo or {}).get("financialSnapshot")
    return snapshot if isinstance(snapshot, dict) else None


def _structured_memo_concise_analysis(structured_memo):
    analysis = (structured_memo or {}).get("concise_analysis") or (structured_memo or {}).get("conciseAnalysis")
    return analysis if isinstance(analysis, dict) else None


def _structured_memo_with_xero_metrics(draft):
    # Historical values must never be replaced during a read.
    from startup_updates.revisions import frozen_memo
    return frozen_memo(draft)


def _serialize_draft_for_form(draft):
    from startup_updates.revisions import revision_payload
    from startup_updates.financial_history import history_payload, history_selection, history_owner_preview
    structured_memo = _structured_memo_with_xero_metrics(draft)
    video_metadata = _structured_memo_video_metadata(structured_memo)
    month_value = draft.month
    from startup_updates.update_identity import identity_payload
    return {
        **identity_payload(draft, structured_memo),
        "id": draft.id,
        **(revision_payload(draft.current_revision) if draft.current_revision_id else {}),
        "audienceVisibility": structured_memo.get("_audience_visibility", ["just_me"]),
        "month": calendar.month_name[month_value.month],
        "year": month_value.year,
        **({"startupOverview": _structured_memo_text(structured_memo, "startupOverview") or ""}
           if "startupOverview" in structured_memo else {}),
        "summary": _structured_memo_text(structured_memo, "summary", "topline"),
        "sourceUrl": _structured_memo_text(structured_memo, "sourceUrl", "source_url"),
        "manualDocuments": _structured_memo_manual_documents(structured_memo),
        "coverImage": (structured_memo or {}).get("cover_image"),
        "coverImageUrl": ((structured_memo or {}).get("cover_image") or {}).get("url"),
        "videoUrl": _structured_memo_video_url(structured_memo),
        "videoContentType": _structured_memo_text(video_metadata, "content_type", "contentType"),
        "videoOriginalFilename": _structured_memo_text(video_metadata, "original_filename", "originalFilename"),
        "videoStoragePath": _structured_memo_text(video_metadata, "storage_path", "storagePath"),
        "videoFileSizeBytes": video_metadata.get("file_size_bytes"),
        "highlights": _join_named_sections(structured_memo, _HIGHLIGHT_SECTIONS),
        "challenges": _join_text_items_with_newlines(structured_memo.get("lowlights")),
        "asks": _join_named_sections(structured_memo, [
            ("", "asks"),
        ]),
        "learnings": _structured_memo_section_text(structured_memo, "learnings"),
        "next30Days": _structured_memo_section_text(structured_memo, "next_30_days"),
        "metrics": _extract_metrics(structured_memo),
        "metricSuggestions": _extract_metric_suggestions(structured_memo),
        "displayConfig": _extract_display_config(structured_memo),
        "reportingPeriod": (structured_memo or {}).get("reporting_period"),
        "evidenceWarnings": (structured_memo or {}).get("evidence_warnings", []),
        "metricHistory": (structured_memo or {}).get("metric_history", {}),
        "financialHistory": history_payload(structured_memo.get("financial_history")),
        "financialHistorySelection": history_selection(structured_memo.get("financial_history")),
        "financialHistoryOwnerPreview": history_owner_preview(structured_memo.get("financial_history")),
        "financialHistoryAudiencePreview": history_owner_preview(structured_memo.get("financial_history"), share_amounts=False),
        "financialSnapshot": _structured_memo_financial_snapshot(structured_memo),
        "conciseAnalysis": _structured_memo_concise_analysis(structured_memo),
        "presentationMode": _structured_memo_text(structured_memo, "presentation_mode", "presentationMode"),
    }


def _split_editor_text(value):
    return [
        item.strip()
        for item in str(value or "").replace("\r\n", "\n").split("\n")
        if item.strip()
    ]


def _optional_text(value):
    if value is None:
        return None

    text = str(value).strip()
    return text or None


def _structured_memo_text(structured_memo, *keys):
    for key in keys:
        value = _optional_text((structured_memo or {}).get(key))
        if value:
            return value
    return None


def _structured_memo_video_url(structured_memo):
    video_url = _structured_memo_text(structured_memo, "videoUrl", "video_url")
    if video_url:
        return video_url

    video_payload = (structured_memo or {}).get("video") or {}
    if isinstance(video_payload, dict):
        return _structured_memo_text(video_payload, "url", "videoUrl", "video_url")
    return None


def _structured_memo_video_metadata(structured_memo):
    video_payload = (structured_memo or {}).get("video") or {}
    return video_payload if isinstance(video_payload, dict) else {}


def _build_manual_kpi_snapshot(metrics):
    snapshot = []
    for metric_key in (metrics or {}):
        label = MANUAL_METRIC_LABELS.get(metric_key, metric_key)
        value = str((metrics or {}).get(metric_key) or "").strip()
        if not value:
            continue
        snapshot.append(
            {
                "metric_key": metric_key,
                "label": label,
                "value": value,
                "value_text": value,
            }
        )
    return snapshot


def _build_manual_structured_memo(payload):
    memo = {
        "highlights": _split_editor_text(payload.get("highlights")),
        "lowlights": _split_editor_text(payload.get("challenges")),
        "asks": _split_editor_text(payload.get("asks")),
        "learnings": _split_editor_text(payload.get("learnings")),
        "next_30_days": _split_editor_text(payload.get("next30Days")),
        "kpi_snapshot": _build_manual_kpi_snapshot(payload.get("metrics") or {}),
        "metric_suggestions": list(payload.get("metricSuggestions") or []),
    }

    if "inputSources" in payload:
        # A future-generation preference is distinct from historical evidence.
        memo["selected_input_sources"] = list(dict.fromkeys(payload["inputSources"]))

    if "coverImage" in payload:
        memo["cover_image"] = payload["coverImage"]

    if "startupOverview" in payload:
        memo["startupOverview"] = str(payload["startupOverview"]).strip()

    if "updateTitle" in payload:
        # Blank clears a custom title back to the numbered monthly default.
        memo["custom_title"] = " ".join(str(payload["updateTitle"] or "").split())

    display_config = payload.get("displayConfig")
    if display_config is not None:
        memo["display_config"] = display_config

    summary = _optional_text(payload.get("summary"))
    manual_summary = _optional_text(payload.get("manualSummary"))
    source_url = _optional_text(payload.get("sourceUrl"))
    video_url = _optional_text(payload.get("videoUrl"))
    video_storage_path = _optional_text(payload.get("videoStoragePath"))
    video_content_type = _optional_text(payload.get("videoContentType"))
    video_original_filename = _optional_text(payload.get("videoOriginalFilename"))
    video_file_size_bytes = payload.get("videoFileSizeBytes")

    if summary:
        memo["summary"] = summary
    elif manual_summary:
        memo["summary"] = manual_summary
    if manual_summary:
        memo["manual_summary"] = manual_summary
    if source_url:
        memo["source_url"] = source_url
    if video_url:
        memo["video_url"] = video_url

    video = {}
    if video_url:
        video["url"] = video_url
    if video_storage_path:
        video["storage_path"] = video_storage_path
    if video_content_type:
        video["content_type"] = video_content_type
    if video_original_filename:
        video["original_filename"] = video_original_filename
    if video_file_size_bytes is not None:
        video["file_size_bytes"] = video_file_size_bytes
    if video:
        memo["video"] = video

    manual_documents = payload.get("manualDocuments") or []
    if manual_documents:
        memo["manual_documents"] = list(manual_documents)

    financial_snapshot = payload.get("financialSnapshot") or payload.get("financial_snapshot")
    if isinstance(financial_snapshot, dict):
        memo["financial_snapshot"] = financial_snapshot
    concise_analysis = payload.get("conciseAnalysis") or payload.get("concise_analysis")
    if isinstance(concise_analysis, dict):
        memo["concise_analysis"] = concise_analysis
    presentation_mode = _optional_text(payload.get("presentationMode") or payload.get("presentation_mode"))
    if presentation_mode:
        memo["presentation_mode"] = presentation_mode

    return memo


def _serialize_monthly_update(draft, structured_memo=None, *, published=False, shared=None, include_evidence=True):
    from .progress import public_chart_payload
    from startup_updates.financial_history import history_payload, history_selection, history_owner_preview
    from startup_updates.revisions import frozen_memo, revision_payload
    revision = draft.published_revision if published and draft.published_revision_id else draft.current_revision
    if revision:
        structured_memo = frozen_memo(draft, published=published and bool(draft.published_revision_id))
    if structured_memo is None:
        structured_memo = _structured_memo_with_xero_metrics(draft)
    video_metadata = _structured_memo_video_metadata(structured_memo)
    published_at = getattr(draft, "published_at", None)
    if revision and revision.pk != draft.published_revision_id:
        published_at = None
    from startup_updates.update_identity import identity_payload
    value = {
        **identity_payload(draft, structured_memo),
        "id": draft.id,
        **(revision_payload(revision, include_evidence=include_evidence and not published and not shared) if revision else {}),
        "evidenceStatus": "snapshot" if revision and not revision.validation.get("legacy_unverified") else "legacy_unverified",
        "metricEvidence": {item.get("metric_key"): {key: item.get(key) for key in ("quality", "label", "unit", "source_provider", "basis", "limitations")} for item in structured_memo.get("kpi_snapshot", []) if isinstance(item, dict)},
        "isoMonth": draft.month.isoformat(),
        "month": f"{calendar.month_name[draft.month.month]} {draft.month.year}",
        "monthName": calendar.month_name[draft.month.month],
        "year": draft.month.year,
        "date": draft.updated_at.isoformat(),
        "status": draft.status,
        "visibility": "published" if published_at else "private",
        "audienceVisibility": structured_memo.get("_audience_visibility") or monthly_update_visibility(draft),
        "publishedAt": published_at.isoformat() if published_at else None,
        **({"startupOverview": _structured_memo_text(structured_memo, "startupOverview") or ""}
           if "startupOverview" in structured_memo else {}),
        "summary": _structured_memo_text(structured_memo, "summary", "topline"),
        "sourceUrl": _structured_memo_text(structured_memo, "sourceUrl", "source_url"),
        "manualDocuments": _structured_memo_manual_documents(structured_memo),
        "coverImage": (structured_memo or {}).get("cover_image"),
        "coverImageUrl": ((structured_memo or {}).get("cover_image") or {}).get("url"),
        "videoUrl": _structured_memo_video_url(structured_memo),
        "videoContentType": _structured_memo_text(video_metadata, "content_type", "contentType"),
        "videoOriginalFilename": _structured_memo_text(video_metadata, "original_filename", "originalFilename"),
        "videoStoragePath": _structured_memo_text(video_metadata, "storage_path", "storagePath"),
        "videoFileSizeBytes": video_metadata.get("file_size_bytes"),
        "metrics": _extract_metrics(structured_memo),
        "metricSuggestions": _extract_metric_suggestions(structured_memo),
        "highlights": _join_named_sections(structured_memo, _HIGHLIGHT_SECTIONS),
        "challenges": _join_text_items_with_newlines(structured_memo.get("lowlights")),
        "asks": _join_named_sections(structured_memo, [
            ("", "asks"),
        ]),
        "learnings": _structured_memo_section_text(structured_memo, "learnings"),
        "next30Days": _structured_memo_section_text(structured_memo, "next_30_days"),
        "displayConfig": _extract_display_config(structured_memo),
        "reportingPeriod": (structured_memo or {}).get("reporting_period"),
        "evidenceWarnings": (structured_memo or {}).get("evidence_warnings", []),
        "metricHistory": (structured_memo or {}).get("metric_history", {}),
        "progressCharts": public_chart_payload(structured_memo.get("progress_charts")),
        "financialHistory": history_payload(structured_memo.get("financial_history")),
        "financialHistorySelection": history_selection(structured_memo.get("financial_history")),
        "financialHistoryOwnerPreview": history_owner_preview(structured_memo.get("financial_history")),
        "financialHistoryAudiencePreview": history_owner_preview(structured_memo.get("financial_history"), share_amounts=False),
        "financialSnapshot": _structured_memo_financial_snapshot(structured_memo),
        "conciseAnalysis": _structured_memo_concise_analysis(structured_memo),
        "presentationMode": _structured_memo_text(structured_memo, "presentation_mode", "presentationMode"),
    }
    from startup_updates.disclosure import financial_chart, shared_update
    value["financialChart"] = financial_chart(value, metric_items=structured_memo.get("kpi_snapshot"))
    if shared is None:
        shared = published and any(audience in value["audienceVisibility"] for audience in ("community", "public"))
        if published and not shared and isinstance(structured_memo.get("progress_charts"), list):
            # Preserve the saved disclosure selection on legacy published views.
            # Owner evidence is available through the explicit shared=False path.
            value.update(metrics={}, metricEvidence={}, metricSuggestions={}, metricHistory={},
                financialSnapshot=None, conciseAnalysis=None, financialChart=None)
    if shared:
        return shared_update(value, metric_items=structured_memo.get("kpi_snapshot"),
            financial_history=structured_memo.get("financial_history"))
    return value


def _serialize_draft_bundle(drafts):
    if not drafts:
        return None

    current = _serialize_draft_for_form(drafts[0])
    past_months = []
    for draft in drafts[1:3]:
        structured_memo = _structured_memo_with_xero_metrics(draft)
        month_value = draft.month
        past_months.append(
            {
                "month": f"{calendar.month_name[month_value.month]} {month_value.year}",
                **({"startupOverview": _structured_memo_text(structured_memo, "startupOverview") or ""}
                   if "startupOverview" in structured_memo else {}),
                "highlights": _join_named_sections(structured_memo, _HIGHLIGHT_SECTIONS),
                "challenges": _join_text_items_with_newlines(structured_memo.get("lowlights")),
                "asks": _join_named_sections(structured_memo, [
                    ("", "asks"),
                ]),
                "learnings": _structured_memo_section_text(structured_memo, "learnings"),
                "next30Days": _structured_memo_section_text(structured_memo, "next_30_days"),
                "metrics": _extract_metrics(structured_memo),
                "metricSuggestions": _extract_metric_suggestions(structured_memo),
            }
        )

    return {
        **current,
        "pastMonths": past_months,
    }


def _serialize_email_draft_month(draft):
    from startup_updates.revisions import revision_payload
    structured_memo = _structured_memo_with_xero_metrics(draft)
    video_metadata = _structured_memo_video_metadata(structured_memo)
    month_value = draft.month
    from startup_updates.update_identity import identity_payload
    return {
        **identity_payload(draft, structured_memo),
        "draftId": draft.id,
        **(revision_payload(draft.current_revision) if draft.current_revision_id else {}),
        "isoMonth": month_value.isoformat(),
        "month": calendar.month_name[month_value.month],
        "year": month_value.year,
        **({"startupOverview": _structured_memo_text(structured_memo, "startupOverview") or ""}
           if "startupOverview" in structured_memo else {}),
        "summary": _structured_memo_text(structured_memo, "summary", "topline"),
        "sourceUrl": _structured_memo_text(structured_memo, "sourceUrl", "source_url"),
        "manualDocuments": _structured_memo_manual_documents(structured_memo),
        "coverImage": (structured_memo or {}).get("cover_image"),
        "coverImageUrl": ((structured_memo or {}).get("cover_image") or {}).get("url"),
        "videoUrl": _structured_memo_video_url(structured_memo),
        "videoContentType": _structured_memo_text(video_metadata, "content_type", "contentType"),
        "videoOriginalFilename": _structured_memo_text(video_metadata, "original_filename", "originalFilename"),
        "videoStoragePath": _structured_memo_text(video_metadata, "storage_path", "storagePath"),
        "videoFileSizeBytes": video_metadata.get("file_size_bytes"),
        "metrics": _extract_metrics(structured_memo),
        "metricSuggestions": _extract_metric_suggestions(structured_memo),
        "highlights": _join_named_sections(structured_memo, _HIGHLIGHT_SECTIONS),
        "challenges": _join_text_items_with_newlines(structured_memo.get("lowlights")),
        "asks": _join_named_sections(structured_memo, [
            ("", "asks"),
        ]),
        "learnings": _structured_memo_section_text(structured_memo, "learnings"),
        "next30Days": _structured_memo_section_text(structured_memo, "next_30_days"),
    }


def _serialize_email_draft_bundle(drafts):
    if not drafts:
        return None

    current = _serialize_email_draft_month(drafts[0])
    past_months = [_serialize_email_draft_month(draft) for draft in reversed(drafts[1:])]
    return {
        "currentMonth": current,
        "pastMonths": past_months,
    }


def _serialize_email_draft_results_bundle(drafts):
    if not drafts:
        return None

    draft_payload = _serialize_draft_bundle(drafts)
    email_payload = _serialize_email_draft_bundle(drafts) or {}
    months = [*email_payload.get("pastMonths", []), email_payload.get("currentMonth")]
    return {
        "draft": draft_payload,
        "currentMonth": email_payload.get("currentMonth"),
        "pastMonths": email_payload.get("pastMonths", []),
        "months": [item for item in months if item],
    }


def _sync_startup_profile(*, startup_profile, organization, company, user):
    sync_startup_profile_from_company(
        startup_profile=startup_profile,
        organization=organization,
        company=company,
        user=user,
    )


def _company_id_from_request(request):
    return (
        request.query_params.get("company_id")
        or request.query_params.get("companyId")
        or request.data.get("company_id")
        or request.data.get("companyId")
    )


def _get_founder_company_context_or_response(request):
    """Resolve the company this request targets.

    An explicit per-request company_id (query param or body) scopes the request
    to that company — the vibe-marketing pattern — so a multi-startup founder's
    tabs can't read or write each other's data through the shared, mutable
    active_company. Without one, falls back to the active company as before.
    """
    from founder_tools.services import get_or_create_founder_profile

    profile = get_or_create_founder_profile(request.user)
    is_founder = profile.role == VibeRaisingProfile.ROLE_FOUNDER
    founders_only = Response({"detail": "Only founders can access this endpoint."}, status=status.HTTP_403_FORBIDDEN)
    company_id = _company_id_from_request(request)
    if company_id:
        try:
            # companies_for_user enforces access; a foreign or unknown id 404s.
            company = membership.companies_for_user(request.user).get(pk=company_id)
        except (VibeRaisingCompany.DoesNotExist, ValueError, DjangoValidationError):
            if not is_founder:
                return None, founders_only
            return None, Response(
                {"detail": "Company not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        ensure_company_organization(company)
    else:
        company = _get_active_company(profile)
        if company is None:
            if not is_founder:
                return None, founders_only
            return None, Response(
                {"detail": "No active company found for this founder."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    # Non-founders reach only shared startups they belong to.
    if not is_founder and company.membership_policy != VibeRaisingCompany.SHARED_ACCESS:
        return None, founders_only
    organization = ensure_company_organization(company)
    domain = organization.domain
    return {
        "profile": profile,
        "company": company,
        "domain": domain,
    }, None


def _ensure_binding_for_company(*, user, company, enforce_ownership=True):
    organization = ensure_company_organization(company)
    startup_profile, _ = StartupProfile.objects.get_or_create(organization=organization)
    if (
        enforce_ownership
        and not _is_admin_user(user)
        and not user_may_use_organization(user, organization)
    ):
        raise DomainOwnershipError()
    _sync_startup_profile(
        startup_profile=startup_profile,
        organization=organization,
        company=company,
        user=user,
    )
    binding = bind_user_to_startup(
        user=user,
        organization=organization,
        google_connection=google_connection_for_org(user, organization, adopt_unassigned=True),
        role="founder",
        is_default_for_gmail=True,
    )
    return organization, startup_profile, binding


def _normalize_vibe_raising_video_content_type(*, content_type="", filename=""):
    content_type = str(content_type or "").split(";")[0].strip().lower()
    if content_type in VIBE_RAISING_VIDEO_CONTENT_TYPES:
        return content_type

    filename = str(filename or "")
    guessed_type, _encoding = mimetypes.guess_type(filename)
    if guessed_type and guessed_type in VIBE_RAISING_VIDEO_CONTENT_TYPES:
        return guessed_type

    extension = Path(filename).suffix.lower()
    return VIBE_RAISING_VIDEO_EXTENSION_CONTENT_TYPES.get(extension, "")


def _resolve_vibe_raising_video_content_type(uploaded_file):
    return _normalize_vibe_raising_video_content_type(
        content_type=getattr(uploaded_file, "content_type", ""),
        filename=getattr(uploaded_file, "name", ""),
    )


def _parse_vibe_raising_video_size(raw_size):
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        return None
    return size if size >= 0 else None


def _validate_vibe_raising_video_metadata(*, filename, content_type, file_size_bytes):
    resolved_content_type = _normalize_vibe_raising_video_content_type(
        content_type=content_type,
        filename=filename,
    )
    if not resolved_content_type:
        raise ValueError("Uploaded file must be a supported video.")

    parsed_size = _parse_vibe_raising_video_size(file_size_bytes)
    if parsed_size is None:
        raise ValueError("fileSizeBytes is required.")

    if parsed_size > MAX_VIBE_RAISING_VIDEO_SIZE_BYTES:
        raise ValueError(
            f"Video exceeds maximum size of {MAX_VIBE_RAISING_VIDEO_SIZE_BYTES // (1024 * 1024)} MB."
        )

    return resolved_content_type, parsed_size


def _vibe_raising_video_storage_prefix(*, user, organization):
    return os.path.join(
        "vibe-raising",
        "update-videos",
        f"org-{organization.id}",
        f"user-{user.id}",
    )


def _vibe_raising_video_storage_path(*, user, organization, filename, content_type):
    stem = slugify(Path(filename or "update-video").stem) or "update-video"
    extension = Path(filename or "").suffix.lower()
    if extension not in VIBE_RAISING_VIDEO_EXTENSION_CONTENT_TYPES:
        extension = mimetypes.guess_extension(content_type) or ".mp4"

    timestamp = timezone.now().strftime("%Y%m%d%H%M%S")
    return os.path.join(
        _vibe_raising_video_storage_prefix(user=user, organization=organization),
        f"{timestamp}-{stem}-{uuid4().hex[:8]}{extension}",
    )


def _store_vibe_raising_update_video(*, user, organization, video_file):
    content_type = _resolve_vibe_raising_video_content_type(video_file)
    if not content_type:
        raise ValueError("Uploaded file must be a supported video.")

    if video_file.size > MAX_VIBE_RAISING_VIDEO_SIZE_BYTES:
        raise ValueError(
            f"Video exceeds maximum size of {MAX_VIBE_RAISING_VIDEO_SIZE_BYTES // (1024 * 1024)} MB."
        )

    filename = video_file.name or "update-video"
    storage_path = _vibe_raising_video_storage_path(
        user=user,
        organization=organization,
        filename=filename,
        content_type=content_type,
    )
    video_url = upload_file_to_storage(video_file, storage_path, content_type=content_type)

    return {
        "videoUrl": video_url,
        "storagePath": storage_path,
        "contentType": content_type,
        "fileSizeBytes": video_file.size,
        "originalFilename": filename,
    }


def _create_vibe_raising_signed_video_upload(*, user, organization, filename, content_type, file_size_bytes):
    resolved_content_type, parsed_size = _validate_vibe_raising_video_metadata(
        filename=filename,
        content_type=content_type,
        file_size_bytes=file_size_bytes,
    )
    storage_path = _vibe_raising_video_storage_path(
        user=user,
        organization=organization,
        filename=filename,
        content_type=resolved_content_type,
    )
    upload_url = create_signed_upload_url(
        storage_path,
        resolved_content_type,
        expires_in=VIBE_RAISING_SIGNED_UPLOAD_TTL,
    )
    expires_at = timezone.now() + VIBE_RAISING_SIGNED_UPLOAD_TTL
    return {
        "uploadUrl": upload_url,
        "storagePath": storage_path,
        "contentType": resolved_content_type,
        "fileSizeBytes": parsed_size,
        "expiresAt": expires_at.isoformat(),
        "maxUploadBytes": MAX_VIBE_RAISING_VIDEO_SIZE_BYTES,
        "requiredHeaders": {"Content-Type": resolved_content_type},
    }


def _complete_vibe_raising_signed_video_upload(
    *,
    user,
    organization,
    storage_path,
    filename,
    content_type,
    file_size_bytes,
):
    expected_prefix = f"{_vibe_raising_video_storage_prefix(user=user, organization=organization)}/"
    if not str(storage_path or "").startswith(expected_prefix):
        raise ValueError("Invalid upload path.")

    resolved_content_type, parsed_size = _validate_vibe_raising_video_metadata(
        filename=filename,
        content_type=content_type,
        file_size_bytes=file_size_bytes,
    )
    finalized = finalize_uploaded_storage_object(storage_path, content_type=resolved_content_type)
    actual_size = int(finalized.get("fileSizeBytes") or parsed_size)
    if actual_size > MAX_VIBE_RAISING_VIDEO_SIZE_BYTES:
        raise ValueError(
            f"Video exceeds maximum size of {MAX_VIBE_RAISING_VIDEO_SIZE_BYTES // (1024 * 1024)} MB."
        )
    if parsed_size and actual_size and parsed_size != actual_size:
        raise ValueError("Uploaded video size does not match the finalized object.")

    return {
        "videoUrl": finalized["url"],
        "storagePath": storage_path,
        "contentType": finalized.get("contentType") or resolved_content_type,
        "fileSizeBytes": actual_size,
        "originalFilename": filename or "update-video",
    }


def _is_admin_user(user):
    return bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))


def _resolve_owned_organization(*, user, domain):
    """Organization for ``domain``, but only if ``user`` is entitled to it.

    Replaces the old ``Organization.objects.filter(domain=domain).first()``
    fallback, which let any founder read another startup's tenant just by typing
    its domain into their company settings. Returns ``None`` (caller renders an
    empty tenant) when the domain belongs to a different founder. Admins are
    unrestricted.
    """
    normalized = normalize_domain(domain or "")
    if not normalized:
        return None
    organization = Organization.objects.filter(domain=normalized).first()
    if organization is None:
        return None
    if _is_admin_user(user):
        return organization
    if not user_may_use_organization(user, organization):
        return None
    return organization


def _normalize_vibe_raising_manual_document_content_type(*, content_type="", filename=""):
    content_type = str(content_type or "").split(";")[0].strip().lower()
    if content_type in VIBE_RAISING_MANUAL_DOCUMENT_CONTENT_TYPES:
        return content_type

    filename = str(filename or "")
    guessed_type, _encoding = mimetypes.guess_type(filename)
    if guessed_type and guessed_type in VIBE_RAISING_MANUAL_DOCUMENT_CONTENT_TYPES:
        return guessed_type

    extension = Path(filename or "").suffix.lower()
    return VIBE_RAISING_MANUAL_DOCUMENT_EXTENSION_CONTENT_TYPES.get(extension, "")


def _parse_vibe_raising_manual_document_size(raw_size):
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        return None
    return size if size >= 0 else None


def _validate_vibe_raising_manual_document_metadata(*, filename, content_type, file_size_bytes):
    resolved_content_type = _normalize_vibe_raising_manual_document_content_type(
        content_type=content_type,
        filename=filename,
    )
    if not resolved_content_type:
        raise ValueError("Uploaded file must be a supported document.")

    parsed_size = _parse_vibe_raising_manual_document_size(file_size_bytes)
    if parsed_size is None:
        raise ValueError("fileSizeBytes is required.")

    if parsed_size > MAX_VIBE_RAISING_MANUAL_DOCUMENT_SIZE_BYTES:
        raise ValueError(
            f"Document exceeds maximum size of {MAX_VIBE_RAISING_MANUAL_DOCUMENT_SIZE_BYTES // (1024 * 1024)} MB."
        )

    return resolved_content_type, parsed_size


def _vibe_raising_manual_document_storage_prefix(*, user, organization, company):
    return os.path.join(
        "vibe-raising",
        "manual-documents",
        f"org-{organization.id}",
        f"company-{company.id}",
        f"user-{user.id}",
    )


def _vibe_raising_manual_document_storage_path(*, user, organization, company, filename, content_type):
    stem = slugify(Path(filename or "manual-document").stem) or "manual-document"
    extension = Path(filename or "").suffix.lower()
    if extension not in VIBE_RAISING_MANUAL_DOCUMENT_EXTENSION_CONTENT_TYPES:
        extension = mimetypes.guess_extension(content_type) or ".txt"

    timestamp = timezone.now().strftime("%Y%m%d%H%M%S")
    return os.path.join(
        _vibe_raising_manual_document_storage_prefix(user=user, organization=organization, company=company),
        f"{timestamp}-{stem}-{uuid4().hex[:8]}{extension}",
    )


def _create_vibe_raising_signed_manual_document_upload(
    *,
    user,
    organization,
    company,
    filename,
    content_type,
    file_size_bytes,
):
    resolved_content_type, parsed_size = _validate_vibe_raising_manual_document_metadata(
        filename=filename,
        content_type=content_type,
        file_size_bytes=file_size_bytes,
    )
    storage_path = _vibe_raising_manual_document_storage_path(
        user=user,
        organization=organization,
        company=company,
        filename=filename,
        content_type=resolved_content_type,
    )
    upload_url = create_signed_upload_url(
        storage_path,
        resolved_content_type,
        expires_in=VIBE_RAISING_SIGNED_UPLOAD_TTL,
    )
    expires_at = timezone.now() + VIBE_RAISING_SIGNED_UPLOAD_TTL
    return {
        "uploadUrl": upload_url,
        "storagePath": storage_path,
        "contentType": resolved_content_type,
        "fileSizeBytes": parsed_size,
        "expiresAt": expires_at.isoformat(),
        "maxUploadBytes": MAX_VIBE_RAISING_MANUAL_DOCUMENT_SIZE_BYTES,
        "requiredHeaders": {"Content-Type": resolved_content_type},
    }


def _serialize_manual_document(document: StartupManualDocument):
    return {
        "id": str(document.id),
        "originalFilename": document.original_filename,
        "contentType": document.content_type,
        "fileSizeBytes": document.file_size_bytes,
        "extractionStatus": document.extraction_status,
        "textSizeChars": document.text_size_chars,
        "parseNotes": document.parse_notes,
        "lastError": document.last_error,
        "createdAt": document.created_at.isoformat() if document.created_at else None,
        "updatedAt": document.updated_at.isoformat() if document.updated_at else None,
    }


def _serialize_manual_document_for_memo(document: StartupManualDocument):
    return {
        "id": str(document.id),
        "original_filename": document.original_filename,
        "content_type": document.content_type,
        "file_size_bytes": document.file_size_bytes,
        "extraction_status": document.extraction_status,
        "text_size_chars": document.text_size_chars,
        "created_at": document.created_at.isoformat() if document.created_at else None,
    }


def _get_manual_document_company_context_or_response(request):
    requested_company_id = (
        str(request.data.get("companyId") or request.data.get("company_id") or "").strip()
        if hasattr(request, "data")
        else ""
    ) or str(request.query_params.get("companyId") or request.query_params.get("company_id") or "").strip()

    if requested_company_id and _is_admin_user(request.user):
        company = get_object_or_404(
            VibeRaisingCompany.objects.select_related("profile", "profile__user", "organization"),
            id=requested_company_id,
        )
        domain = normalize_domain(company.domain or "")
        if not domain:
            return None, Response(
                {"detail": "Add a company domain before uploading documents."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        organization, _startup_profile, binding = _ensure_binding_for_company(
            user=company.profile.user,
            company=company,
            enforce_ownership=False,
        )
        return {
            "profile": company.profile,
            "company": company,
            "domain": domain,
            "organization": organization,
            "binding": binding,
        }, None

    context, error_response = _get_founder_company_context_or_response(request)
    if error_response:
        return None, error_response
    if not context["domain"]:
        return None, Response(
            {"detail": "Add a company domain before uploading documents."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    organization, _startup_profile, binding = _ensure_binding_for_company(
        user=request.user,
        company=context["company"],
    )
    return {
        **context,
        "organization": organization,
        "binding": binding,
    }, None


def _manual_document_access_allowed(user, document: StartupManualDocument, *, active_company=None):
    if _is_admin_user(user):
        return True
    if active_company is None or document.company_id != active_company.id:
        return False
    if active_company.membership_policy == VibeRaisingCompany.SHARED_ACCESS:
        return membership.has_membership(user, active_company)
    return document.created_by_id == user.id or (
        document.company.profile_id and document.company.profile.user_id == user.id
    )


def _get_accessible_manual_document_or_response(request, document_id):
    document = get_object_or_404(
        StartupManualDocument.objects.select_related("organization", "company", "company__profile"),
        id=document_id,
    )
    if _is_admin_user(request.user):
        return document, None

    context, error_response = _get_founder_company_context_or_response(request)
    if error_response:
        return None, error_response
    if not _manual_document_access_allowed(request.user, document, active_company=context["company"]):
        return None, Response({"detail": "Document not found."}, status=status.HTTP_404_NOT_FOUND)
    return document, None


def _complete_vibe_raising_signed_manual_document_upload(
    *,
    user,
    organization,
    company,
    storage_path,
    filename,
    content_type,
    file_size_bytes,
):
    expected_prefix = f"{_vibe_raising_manual_document_storage_prefix(user=user, organization=organization, company=company)}/"
    if not str(storage_path or "").startswith(expected_prefix):
        raise ValueError("Invalid upload path.")

    resolved_content_type, parsed_size = _validate_vibe_raising_manual_document_metadata(
        filename=filename,
        content_type=content_type,
        file_size_bytes=file_size_bytes,
    )
    finalized = finalize_private_uploaded_storage_object(storage_path, content_type=resolved_content_type)
    actual_size = int(finalized.get("fileSizeBytes") or parsed_size)
    if actual_size > MAX_VIBE_RAISING_MANUAL_DOCUMENT_SIZE_BYTES:
        raise ValueError(
            f"Document exceeds maximum size of {MAX_VIBE_RAISING_MANUAL_DOCUMENT_SIZE_BYTES // (1024 * 1024)} MB."
        )
    if parsed_size and actual_size and parsed_size != actual_size:
        raise ValueError("Uploaded document size does not match the finalized object.")

    raw_bytes = download_storage_object_bytes(storage_path)
    parsed = parse_manual_document(
        filename=filename or "manual-document",
        content_type=finalized.get("contentType") or resolved_content_type,
        raw_bytes=raw_bytes,
    )
    document = StartupManualDocument.objects.create(
        organization=organization,
        company=company,
        created_by=user,
        original_filename=filename or "manual-document",
        content_type=finalized.get("contentType") or resolved_content_type,
        file_size_bytes=actual_size,
        storage_path=storage_path,
        extraction_status=parsed.extraction_status,
        extracted_text=parsed.extracted_text,
        text_size_chars=len(parsed.extracted_text or ""),
        parse_notes=parsed.parse_notes,
        last_error=parsed.last_error,
        metadata={
            "storage_updated": finalized.get("updated"),
        },
    )
    return document


def _get_run_result_payload(run) -> dict:
    payload = run.result or {}
    return payload if isinstance(payload, dict) else {}


def _get_run_meta(run) -> dict:
    payload = _get_run_result_payload(run)
    meta = payload.get(VALLEY_META_KEY) or {}
    return meta if isinstance(meta, dict) else {}


def _get_run_generated_draft_months(run) -> list[str]:
    payload = _get_run_result_payload(run)
    raw_months = payload.get("generated_draft_months") or (run.run_request or {}).get("draft_months") or []
    if not isinstance(raw_months, (list, tuple)):
        return []

    months = []
    for item in raw_months:
        text = str(item or "").strip()
        if text:
            months.append(text)
    return months


def _get_email_draft_display_stage(current_step: Optional[str]) -> str:
    step_key = str(current_step or "").strip() or RUN_STEP_ORDER[0]
    return EMAIL_DRAFT_DISPLAY_STAGES.get(step_key, "Preparing company context")


def _count_completed_run_steps(run, step_states) -> tuple[int, int]:
    ordered_steps = list(run.step_order or RUN_STEP_ORDER)
    if not ordered_steps:
        return 0, 0

    completed_count = 0
    for step_key in ordered_steps:
        if step_states.get(step_key, {}).get("status") in {
            ContentFactoryStepStatus.COMPLETED,
            ContentFactoryStepStatus.SKIPPED,
        }:
            completed_count += 1

    if run.status == ContentFactoryRunStatus.COMPLETED:
        completed_count = len(ordered_steps)

    return completed_count, len(ordered_steps)


def _founder_can_resume(run, user) -> bool:
    """True only when the resume endpoint will accept this founder's "Try again"."""
    from startup_updates.execution import resume_refusal
    if run is None or run.status not in {ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.BLOCKED}:
        return False
    if resume_refusal(run, resume=True) is not None:
        return False
    if user is None:
        return True
    binding_id = (run.run_request or {}).get("binding_id")
    if not binding_id or run.organization_id is None:
        return False
    return UserStartupBinding.objects.filter(pk=binding_id, user=user, organization_id=run.organization_id).exists()


def _serialize_run_progress(run, user=None, *, step_states=None):
    if not run:
        return None
    from startup_updates.execution import blocked_by_checkpoint_size
    from startup_updates.failure_kinds import failure_kind, is_founder_stop
    from content_factory.founder_outcomes import monthly_due_by, monthly_outcome
    from startup_updates.run_queue import acknowledged, liveness_payload, needs_redispatch

    if step_states is None:
        step_states = {key: {"status": status} for key, status in run.steps.values_list("step_key", "status")}
    completed_steps, total_steps = _count_completed_run_steps(run, step_states)
    meta = _get_run_meta(run)
    target_month = get_startup_update_run_target_month(run)
    size_stopped = blocked_by_checkpoint_size(run)
    visible_status = ContentFactoryRunStatus.FAILED if size_stopped else run.status
    liveness = liveness_payload(run)
    outcome = monthly_outcome(status=visible_status, kind=failure_kind(run), founder_can_fix=is_founder_stop(run),
                              next_retry_at=liveness.get("nextRetryAt"))
    return {
        "runId": run.run_id,
        "status": visible_status,
        "currentStep": run.current_step,
        "completedSteps": completed_steps,
        "totalSteps": total_steps,
        "displayStage": _get_email_draft_display_stage(run.current_step),
        "lastHeartbeatAt": meta.get("last_heartbeat_at"),
        # Offered only when the resume endpoint will accept it (R5).
        "canRetry": _founder_can_resume(run, user) if (size_stopped or run.status in {
            ContentFactoryRunStatus.FAILED,
            ContentFactoryRunStatus.DENIED,
        }) else False,
        # A fresh run for the same update always works once this one ended.
        "canStartAgain": visible_status in {
            ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.DENIED, ContentFactoryRunStatus.CANCELLED,
        },
        # "Restart now" for a run nobody is working on.
        "canRestart": needs_redispatch(run),
        "acknowledged": acknowledged(run),
        # Why it stopped (startup_updates.failure_kinds). founderCanFix: the
        # founder's next step, shown as "add notes or a document", not as an error.
        "failureKind": failure_kind(run),
        "founderCanFix": is_founder_stop(run),
        **liveness,
        # Plan F2: the one of six founder outcomes every surface shows.
        "outcome": outcome,
        # When a "fixing" founder hears from us (one business day after the stop).
        "dueBy": monthly_due_by(outcome, run.updated_at),
        "terminalState": (
            visible_status
            if visible_status in {
                ContentFactoryRunStatus.COMPLETED,
                ContentFactoryRunStatus.FAILED,
                ContentFactoryRunStatus.DENIED,
                ContentFactoryRunStatus.CANCELLED,
            }
            else None
        ),
        "generatedDraftMonths": _get_run_generated_draft_months(run),
        "targetMonth": target_month.isoformat() if target_month else None,
    }


def _get_recent_drafts_for_organization(organization):
    if organization is None:
        return []
    from startup_updates.monthly_groups import monthly_representatives
    return list(monthly_representatives(organization.monthly_update_drafts.all()).order_by("-month", "-updated_at")[:3])


def _get_drafts_for_run(run):
    if run is None:
        return []
    return list(run.monthly_update_drafts.order_by("-month", "-updated_at"))


def _build_status_payload(*, user, company, domain):
    company_payload = _serialize_company_summary(company)

    if not domain:
        return {
            "state": "needs_domain",
            "googleConnected": False,
            **gmail_scope_status_payload(None),
            "company": company_payload,
            "run": None,
            "draft": None,
            "error": "Add a company domain before connecting Gmail.",
        }

    binding = get_default_binding_for_domain(user=user, domain=domain)
    organization = _resolve_owned_organization(user=user, domain=domain)
    # Gmail is per-startup: resolve the connection for THIS company's org.
    google_connection = (
        (binding.google_connection if binding and binding.google_connection else None)
        or google_connection_for_org(user, organization)
    )
    google_connected = bool(google_connection)
    google_scope_status = gmail_scope_status_payload(google_connection)
    google_connection_id = getattr(google_connection, "id", None)
    open_run = (
        get_open_startup_update_run(
            organization=organization,
            google_connection_id=google_connection_id,
        )
        if organization
        else None
    )
    latest_run = (
        get_latest_startup_update_run(
            organization=organization,
            google_connection_id=google_connection_id,
        )
        if organization
        else None
    )
    if organization and (open_run or latest_run):
        runs = ContentFactoryRun.objects.filter(workflow=STARTUP_UPDATE_WORKFLOW, domain=organization.domain)
        open_id = open_run.pk if open_run else None
        if open_run:
            open_run = read_run_status(runs.filter(pk=open_id))
        if latest_run and latest_run.pk == open_id:
            latest_run = open_run
        elif latest_run:
            latest_run = read_run_status(runs.filter(pk=latest_run.pk))
    drafts = (
        list(organization.monthly_update_drafts.order_by("-month", "-updated_at")[:3])
        if organization
        else []
    )
    draft_payload = _serialize_draft_bundle(drafts)
    latest_run_requires_gmail = (
        gmail_required_for_sources((latest_run.run_request or {}).get("input_sources"))
        if latest_run is not None
        else True
    )

    error = None
    if (
        latest_run_requires_gmail
        and not google_scope_status["hasGmailScope"]
        and not (latest_run and (latest_run.run_request or {}).get("source_preflight_version"))
    ):
        state = "needs_google_auth"
    elif open_run is not None:
        state = "processing"
        error = _queued_valley_warning(open_run)
    elif latest_run and latest_run.status == ContentFactoryRunStatus.CANCELLED:
        state = "cancelled"
    elif latest_run and latest_run.status in {
        ContentFactoryRunStatus.FAILED,
        ContentFactoryRunStatus.DENIED,
    }:
        state = "failed"
        error = _run_failure_message(latest_run)
    elif draft_payload:
        state = "ready"
    elif latest_run and latest_run.status == ContentFactoryRunStatus.COMPLETED:
        state = "failed"
        error = "Draft generation completed without producing a draft."
    else:
        state = "failed"
        error = "Draft generation has not started yet."

    return {
        "state": state,
        "googleConnected": google_connected,
        **google_scope_status,
        "company": company_payload,
        "run": _serialize_run_summary(open_run or latest_run),
        "draft": draft_payload,
        "error": error,
    }


def _precheck_generation_sources(user, organization, input_sources, *, manual_document_ids, manual_summary):
    """Return (checks, refusal). The refusal is set only when nothing could be read.

    Documents that are still processing never refuse a start: the worker waits
    for them before drafting, as it did before the pre-check existed.
    """
    from startup_updates.founder_messages import ADD_NOTES_OR_DOCUMENT, NOTHING_TO_READ
    from startup_updates.preflight import (SourcesNotReady, UNSKIPPABLE_SOURCES, require_source_preflight,
        skip_failed_checks, skipped_source_entry)
    try:
        return require_source_preflight(user=user, organization=organization, input_sources=input_sources,
            manual_document_ids=manual_document_ids, manual_summary=manual_summary), None
    except SourcesNotReady as exc:
        checks = exc.detail["sourceChecks"]
    blocked_input = any(c.get("status") != "ready" and c.get("provider") in UNSKIPPABLE_SOURCES for c in checks)
    documents_processing = blocked_input and bool(manual_document_ids)
    skipped = {}
    if documents_processing:
        # The documents remain usable input once processed; the other tools
        # only decide which ones the run leaves out.
        skip_failed_checks(checks, skipped)
        return checks, None
    if skip_failed_checks(checks, skipped):
        return checks, None
    return checks, Response({
        "code": "startup_update_sources_unavailable",
        "detail": ADD_NOTES_OR_DOCUMENT if blocked_input else NOTHING_TO_READ,
        "sourceChecks": checks,
        "sourceWarningList": [skipped_source_entry(c) for c in checks
            if c.get("status") != "ready" and c.get("provider") not in UNSKIPPABLE_SOURCES],
    }, status=status.HTTP_409_CONFLICT)


def _top_level_source_warnings(run):
    from startup_updates.founder_messages import run_source_warnings
    from startup_updates.preflight import PROVIDERS as UPDATE_SOURCE_KEYS
    if run is None:
        return []
    legacy = merge_source_warnings(
        {key: value.get("warnings", []) for key, value in ((run.run_request or {}).get("external_context") or {}).items()
            if isinstance(value, dict) and key in UPDATE_SOURCE_KEYS},
        (run.result or {}).get("source_warnings") or {},
    )
    return run_source_warnings(run, legacy)


def _build_email_draft_payload(
    *,
    request,
    user,
    company,
    domain,
    run_id: Optional[str] = None,
    target_month: Optional[date] = None,
    progress_only: bool = False,
):
    from startup_updates.execution import blocked_by_checkpoint_size

    company_payload = _serialize_company_summary(company)
    auth_url = _build_google_oauth_url(request)
    requested_target_month = target_month

    if not domain:
        return {
            "state": "needs_domain",
            "gmailConnected": False,
            **gmail_scope_status_payload(None),
            "company": company_payload,
            "authUrl": auth_url,
            "run": None,
            "draft": None,
            "runId": None,
            "status": None,
            "currentStep": None,
            "stepStates": {},
            "currentMonth": None,
            "pastMonths": [],
            "targetMonth": requested_target_month.isoformat() if requested_target_month else None,
            "requestedTargetMonth": requested_target_month.isoformat() if requested_target_month else None,
            "error": "Add a company domain before connecting Gmail.",
        }

    binding = get_default_binding_for_domain(user=user, domain=domain)
    organization = _resolve_owned_organization(user=user, domain=domain)
    # Gmail is per-startup: resolve the connection for THIS company's org.
    google_connection = (
        (binding.google_connection if binding and binding.google_connection else None)
        or google_connection_for_org(user, organization)
    )
    google_connected = bool(google_connection)
    google_scope_status = gmail_scope_status_payload(google_connection)
    google_connection_id = getattr(google_connection, "id", None)
    latest_run = None
    selected_run = None
    drafts = []
    has_draft = False
    if organization is not None:
        run_queryset = ContentFactoryRun.objects.filter(
            workflow=STARTUP_UPDATE_WORKFLOW,
            domain=organization.domain,
        ).order_by("-updated_at")
        selected_run = read_run_status(run_queryset.filter(run_id=run_id)) if run_id else None
        latest_run = selected_run or get_open_startup_update_run(
            organization=organization,
            google_connection_id=google_connection_id,
            target_month=requested_target_month,
        )
        if latest_run is None and requested_target_month is not None:
            # Historical results can contain large evidence snapshots. Month
            # matching needs only request metadata, and is a last resort.
            months = RunJSONProjection("run_request", {key: (key,) for key in ("target_month", "current_month", "draft_months")})
            for candidate in months.annotate(run_queryset.only("pk")).iterator(chunk_size=128):
                if startup_update_request_target_month(months.read(candidate)) == requested_target_month:
                    latest_run = read_run_status(run_queryset.filter(pk=candidate.pk))
                    break
        elif latest_run is None:
            latest_run = get_latest_startup_update_run(
                organization=organization,
                google_connection_id=google_connection_id,
            )
        if isinstance(latest_run, ContentFactoryRun):
            latest_run = read_run_status(run_queryset.filter(pk=latest_run.pk))
        if progress_only:
            # A poll needs to distinguish a saved draft from an empty completion.
            # The editor and the results endpoint fetch the frozen revision.
            has_draft = (latest_run.monthly_update_drafts if latest_run else organization.monthly_update_drafts).exists()
        else:
            drafts = _get_drafts_for_run(latest_run)
            if requested_target_month is not None and not (latest_run and (latest_run.run_request or {}).get("update_id")):
                target_drafts = list(
                    organization.monthly_update_drafts.monthly_slots().filter(month=requested_target_month).order_by("-month", "-updated_at")
                )
                if target_drafts:
                    drafts = target_drafts
            if not drafts and latest_run is None and selected_run is None and requested_target_month is None:
                drafts = _get_recent_drafts_for_organization(organization)

    draft_payload = _serialize_draft_bundle(drafts)
    email_draft_payload = _serialize_email_draft_bundle(drafts)
    has_draft = has_draft or bool(email_draft_payload)
    run_payload = _serialize_run_summary(latest_run, progress_only=progress_only)
    if latest_run is not None:
        # Reuse the status projection for the decision. Load authoritative
        # checkpoint state only if the poll is going to redispatch this run.
        from startup_updates.run_queue import self_heal
        self_heal(latest_run, load_run=lambda: run_queryset.get(pk=latest_run.pk))
    progress_payload = _serialize_run_progress(latest_run, user, step_states=(run_payload or {}).get("stepStates", {}))
    active_target_month = get_startup_update_run_target_month(latest_run) if latest_run is not None else None
    resolved_target_month = requested_target_month or active_target_month
    latest_run_requires_gmail = (
        gmail_required_for_sources((latest_run.run_request or {}).get("input_sources"))
        if latest_run is not None
        else True
    )

    error = None
    if latest_run is not None and blocked_by_checkpoint_size(latest_run):
        state = "failed"
        error = _run_failure_message(latest_run)
    elif (
        latest_run_requires_gmail
        and not google_scope_status["hasGmailScope"]
        and not (latest_run and (latest_run.run_request or {}).get("source_preflight_version"))
    ):
        state = "auth_required"
    elif latest_run is not None and latest_run.status == ContentFactoryRunStatus.QUEUED:
        state = "queued"
        error = _queued_valley_warning(latest_run)
    elif latest_run is not None and latest_run.status in {
        ContentFactoryRunStatus.RUNNING,
        ContentFactoryRunStatus.BLOCKED,
        ContentFactoryRunStatus.AWAITING_CONFIRMATION,
        ContentFactoryRunStatus.AWAITING_APPROVAL,
        ContentFactoryRunStatus.AWAITING_DELIVERY_MODE,
        ContentFactoryRunStatus.APPROVAL_REQUIRED,
    }:
        state = "running"
    elif latest_run is not None and latest_run.status == ContentFactoryRunStatus.CANCELLED:
        state = "cancelled"
    elif latest_run is not None and latest_run.status == ContentFactoryRunStatus.COMPLETED and has_draft:
        state = "completed"
    elif latest_run and latest_run.status == ContentFactoryRunStatus.COMPLETED:
        state = "failed"
        error = "Draft generation completed without producing a draft."
    elif latest_run and latest_run.status in {
        ContentFactoryRunStatus.FAILED,
        ContentFactoryRunStatus.DENIED,
    }:
        state = "failed"
        error = _run_failure_message(latest_run)
    elif has_draft:
        state = "completed"
    else:
        state = "failed"
        error = "Draft generation has not started yet."

    return {
        "updateId": (latest_run.run_request or {}).get("update_id") if latest_run else None,
        "creationKey": (latest_run.run_request or {}).get("creation_key") if latest_run else None,
        "updateDate": (latest_run.run_request or {}).get("update_date") if latest_run else None,
        "narrativePeriod": (latest_run.run_request or {}).get("narrative_period") if latest_run else None,
        "state": state,
        "gmailConnected": google_connected,
        **google_scope_status,
        "company": company_payload,
        "binding": _serialize_binding_summary(binding),
        "authUrl": auth_url,
        "run": run_payload,
        "progress": progress_payload,
        "draft": draft_payload,
        "runId": run_payload["runId"] if run_payload else None,
        "status": run_payload["status"] if run_payload else None,
        "currentStep": run_payload["currentStep"] if run_payload else None,
        "stepStates": (run_payload or {}).get("stepStates", {}),
        "inputSources": (run_payload or {}).get("inputSources", []),
        "sourceChecks": (run_payload or {}).get("sourceChecks", []),
        # Founder-safe list of tools this run left out or only partly read. Installed
        # desktop builds read a top-level "sourceWarnings" as a dict of string lists,
        # so the list ships under its own key.
        "sourceWarningList": _top_level_source_warnings(latest_run),
        "reviewRequired": bool(latest_run and (latest_run.result or {}).get("review_required")),
        "completedSteps": progress_payload["completedSteps"] if progress_payload else 0,
        "totalSteps": progress_payload["totalSteps"] if progress_payload else len(RUN_STEP_ORDER),
        "displayStage": progress_payload["displayStage"] if progress_payload else _get_email_draft_display_stage(None),
        "lastHeartbeatAt": progress_payload["lastHeartbeatAt"] if progress_payload else None,
        "canRetry": bool(progress_payload and progress_payload["canRetry"] and not (latest_run.result or {}).get("review_required")),
        "canStartAgain": bool(progress_payload and progress_payload["canStartAgain"]),
        "canRestart": bool(progress_payload and progress_payload["canRestart"]),
        "lastActivityAt": progress_payload["lastActivityAt"] if progress_payload else None,
        "stalled": bool(progress_payload and progress_payload["stalled"]),
        "waitingToStart": bool(progress_payload and progress_payload["waitingToStart"]),
        "held": bool(progress_payload and progress_payload["held"]),
        "queuePosition": progress_payload["queuePosition"] if progress_payload else None,
        "nextRetryAt": progress_payload["nextRetryAt"] if progress_payload else None,
        "automaticRetriesLeft": progress_payload["automaticRetriesLeft"] if progress_payload else 0,
        "acknowledged": bool(progress_payload and progress_payload["acknowledged"]),
        "terminalState": progress_payload["terminalState"] if progress_payload else None,
        "generatedDraftMonths": progress_payload["generatedDraftMonths"] if progress_payload else [],
        "targetMonth": resolved_target_month.isoformat() if resolved_target_month else None,
        "requestedTargetMonth": requested_target_month.isoformat() if requested_target_month else None,
        "activeTargetMonth": active_target_month.isoformat() if active_target_month else None,
        "targetMonthConflict": False,
        "currentMonth": (email_draft_payload or {}).get("currentMonth"),
        "pastMonths": (email_draft_payload or {}).get("pastMonths", []),
        "error": error,
    }


def _build_email_draft_results_payload(*, request, user, company, domain, run_id: Optional[str] = None):
    payload = _build_email_draft_payload(
        request=request,
        user=user,
        company=company,
        domain=domain,
        run_id=run_id,
    )

    draft_results = _serialize_email_draft_results_bundle(
        _get_drafts_for_run(
            ContentFactoryRun.objects.filter(
                workflow=STARTUP_UPDATE_WORKFLOW,
                domain=domain,
                run_id=run_id,
            ).only("pk", "run_id").first()
        )
    ) if run_id else None

    if draft_results is None and payload.get("draft") is not None:
        draft_results = {
            "draft": payload.get("draft"),
            "currentMonth": payload.get("currentMonth"),
            "pastMonths": payload.get("pastMonths", []),
            "months": [*payload.get("pastMonths", []), payload.get("currentMonth")],
        }

    return {
        **payload,
        "currentMonth": (draft_results or {}).get("currentMonth"),
        "pastMonths": (draft_results or {}).get("pastMonths", []),
        "months": [item for item in (draft_results or {}).get("months", []) if item],
        "draft": (draft_results or {}).get("draft"),
    }


class VibeRaisingProfileView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        profile = VibeRaisingProfile.objects.select_related("active_company").prefetch_related("companies").filter(
            user=request.user
        ).first()
        if not profile:
            return Response({"detail": "Profile not found."}, status=status.HTTP_404_NOT_FOUND)

        return Response(VibeRaisingProfileSerializer(profile).data, status=status.HTTP_200_OK)

    def post(self, request):
        return self._upsert(request)

    def put(self, request):
        return self._upsert(request)

    def _upsert(self, request):
        serializer = VibeRaisingProfileUpsertSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            profile, _created = VibeRaisingProfile.objects.get_or_create(
                user=request.user,
                defaults={
                    "role": serializer.validated_data["role"],
                    "organization_name": serializer.validated_data["organization_name"],
                },
            )

            profile.role = serializer.validated_data["role"]
            profile.organization_name = serializer.validated_data["organization_name"]
            if profile.role == VibeRaisingProfile.ROLE_INVESTOR:
                profile.active_company = None
            profile.save()

        profile = _get_profile_or_404(request.user)
        return Response(VibeRaisingProfileSerializer(profile).data, status=status.HTTP_200_OK)


def _founder_or_shared_profile(request):
    """Allow an admitted teammate to edit or select their shared startup."""
    from founder_tools.services import get_or_create_founder_profile

    company_id = _company_id_from_request(request)
    if company_id:
        try:
            shared = membership.companies_for_user(request.user).filter(
                pk=company_id, membership_policy=VibeRaisingCompany.SHARED_ACCESS,
            ).exists()
        except (TypeError, ValueError, DjangoValidationError):
            shared = False
        if shared:
            return get_or_create_founder_profile(request.user), None
    return _get_founder_profile_or_response(request.user)


class VibeRaisingCompanyView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        profile, error_response = _founder_or_shared_profile(request)
        if error_response:
            return error_response

        serializer = VibeRaisingCompanyUpsertSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.validated_data

        # A founder may only claim a domain that is unclaimed or already theirs.
        # Without this, setting domain to a rival's value joins you to their
        # tenant (Organization is a unique, shared row keyed by domain).
        requested_domain = data.get("domain")
        company_id = data.get("companyId")
        target_company = membership.companies_for_user(request.user).filter(pk=company_id).first() if company_id else None
        if (
            requested_domain
            and (target_company is None or target_company.domain != requested_domain)
            and not _is_admin_user(request.user)
            and not domain_is_available_to(request.user, requested_domain)
        ):
            raise DomainOwnershipError()

        company_id = data.get("companyId")
        create_new = bool(data.get("createNew", False))
        confirm_domain_change = bool(data.get("confirmDomainChange", False))

        try:
            with transaction.atomic():
                if company_id:
                    company = get_object_or_404(membership.companies_for_user(request.user), pk=company_id)
                    company = membership.lock_company_edit(request.user, company)
                else:
                    company = None if create_new else membership.companies_for_user(request.user).filter(
                        profile=profile, name__iexact=data["name"],
                    ).first()
                    if company is None:
                        company = VibeRaisingCompany(profile=profile)

                if "domain" in data:
                    assert_company_domain_available(
                        profile, data["domain"], exclude_company_id=company.id
                    )
                    if data.get("domain"):
                        # Ownership of the target domain was already checked
                        # above; this renames the org in place when safe, or
                        # 409s when a re-point would strand the org's data.
                        apply_company_domain_change(
                            company, data["domain"], confirmed=confirm_domain_change
                        )

                is_new = company._state.adding
                company.name = data["name"]
                if "domain" in data:
                    company.domain = data["domain"]
                if "abn" in data:
                    set_unverified_company_abn(company, data["abn"])
                if "registered" in data:
                    company.registered = bool(data.get("registered"))
                if "default_audience_visibility" in data:
                    company.default_audience_visibility = data["default_audience_visibility"]
                company.save()

                # Best-effort: stamp the company verified if its ABN/ACN check out. An
                # unverifiable ABN does NOT block setup — it just means no perks (e.g. the
                # coworking discount) until a valid one is provided.
                attempt_company_verification(company, abn=company.abn, acn=data.get("acn"))

                ensure_company_organization(company)
                if is_new:
                    membership.activate_new_company(company, request.user)
                if is_new and profile.active_company_id is None:
                    set_active_company(profile, company)
        except CompanyDomainClaimedError as exc:
            # A claim that raced the check above: the company writes have
            # rolled back, so ops hears about it once and the founder can carry on.
            queue_domain_claim_alert(organization=exc.organization, claimant_user_id=request.user.id)
            return exc.response()
        except DuplicateCompanyDomainError as exc:
            return Response(
                {
                    "detail": str(exc),
                    "code": "duplicate_company_domain",
                    "field": "domain",
                    "companyId": str(exc.existing_company.id),
                },
                status=status.HTTP_409_CONFLICT,
            )
        except CompanyDomainChangeBlocked as exc:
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

        return Response(VibeRaisingCompanySerializer(company).data, status=status.HTTP_200_OK)


class VibeRaisingActiveCompanyView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        profile, error_response = _founder_or_shared_profile(request)
        if error_response:
            return error_response

        serializer = VibeRaisingActiveCompanySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        company = get_object_or_404(
            membership.companies_for_user(request.user),
            pk=serializer.validated_data["companyId"],
        )

        if profile.active_company_id != company.id:
            set_active_company(profile, company)

        return Response(status=status.HTTP_204_NO_CONTENT)


class VibeRaisingVideoUploadView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        if not context["domain"]:
            return Response(
                {"detail": "Add a company domain before uploading videos."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        video_file = request.FILES.get("video")
        if video_file is None:
            return Response({"detail": "video is required"}, status=status.HTTP_400_BAD_REQUEST)

        company = context["company"]
        organization, _startup_profile, _binding = _ensure_binding_for_company(
            user=request.user,
            company=company,
        )

        try:
            payload = _store_vibe_raising_update_video(
                user=request.user,
                organization=organization,
                video_file=video_file,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.exception("Failed to upload Vibe Raising update video")
            return Response(
                {"detail": f"Failed to upload video: {exc}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(payload, status=status.HTTP_201_CREATED)


class VibeRaisingVideoUploadSessionView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        if not context["domain"]:
            return Response(
                {"detail": "Add a company domain before uploading videos."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        original_filename = str(request.data.get("originalFilename") or "").strip() or "update-video"
        content_type = str(request.data.get("contentType") or "").strip()
        file_size_bytes = request.data.get("fileSizeBytes")

        company = context["company"]
        organization, _startup_profile, _binding = _ensure_binding_for_company(
            user=request.user,
            company=company,
        )

        try:
            payload = _create_vibe_raising_signed_video_upload(
                user=request.user,
                organization=organization,
                filename=original_filename,
                content_type=content_type,
                file_size_bytes=file_size_bytes,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.exception("Failed to create Vibe Raising video upload session")
            return Response(
                {"detail": f"Failed to create upload session: {exc}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(payload, status=status.HTTP_201_CREATED)


class VibeRaisingVideoUploadCompleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        if not context["domain"]:
            return Response(
                {"detail": "Add a company domain before uploading videos."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        storage_path = str(request.data.get("storagePath") or "").strip()
        original_filename = str(request.data.get("originalFilename") or "").strip() or "update-video"
        content_type = str(request.data.get("contentType") or "").strip()
        file_size_bytes = request.data.get("fileSizeBytes")
        if not storage_path:
            return Response({"detail": "storagePath is required."}, status=status.HTTP_400_BAD_REQUEST)

        company = context["company"]
        organization, _startup_profile, _binding = _ensure_binding_for_company(
            user=request.user,
            company=company,
        )

        try:
            payload = _complete_vibe_raising_signed_video_upload(
                user=request.user,
                organization=organization,
                storage_path=storage_path,
                filename=original_filename,
                content_type=content_type,
                file_size_bytes=file_size_bytes,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except FileNotFoundError:
            return Response(
                {"detail": "Uploaded video was not found in storage. Please upload it again."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as exc:
            logger.exception("Failed to finalize Vibe Raising update video")
            return Response(
                {"detail": f"Failed to finalize video upload: {exc}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(payload, status=status.HTTP_200_OK)


class VibeRaisingManualDocumentListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        context, error_response = _get_manual_document_company_context_or_response(request)
        if error_response:
            return error_response

        documents = StartupManualDocument.objects.filter(
            organization=context["organization"],
            company=context["company"],
        ).order_by("-created_at")
        return Response(
            {"documents": [_serialize_manual_document(document) for document in documents]},
            status=status.HTTP_200_OK,
        )


class VibeRaisingManualDocumentUploadSessionView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        context, error_response = _get_manual_document_company_context_or_response(request)
        if error_response:
            return error_response

        original_filename = str(request.data.get("originalFilename") or "").strip() or "manual-document"
        content_type = str(request.data.get("contentType") or "").strip()
        file_size_bytes = request.data.get("fileSizeBytes")

        try:
            payload = _create_vibe_raising_signed_manual_document_upload(
                user=request.user,
                organization=context["organization"],
                company=context["company"],
                filename=original_filename,
                content_type=content_type,
                file_size_bytes=file_size_bytes,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.exception("Failed to create Vibe Raising manual document upload session")
            return Response(
                {"detail": f"Failed to create upload session: {exc}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(payload, status=status.HTTP_201_CREATED)


class VibeRaisingManualDocumentUploadCompleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        context, error_response = _get_manual_document_company_context_or_response(request)
        if error_response:
            return error_response

        storage_path = str(request.data.get("storagePath") or "").strip()
        original_filename = str(request.data.get("originalFilename") or "").strip() or "manual-document"
        content_type = str(request.data.get("contentType") or "").strip()
        file_size_bytes = request.data.get("fileSizeBytes")
        if not storage_path:
            return Response({"detail": "storagePath is required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            document = _complete_vibe_raising_signed_manual_document_upload(
                user=request.user,
                organization=context["organization"],
                company=context["company"],
                storage_path=storage_path,
                filename=original_filename,
                content_type=content_type,
                file_size_bytes=file_size_bytes,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except FileNotFoundError:
            return Response(
                {"detail": "Uploaded document was not found in storage. Please upload it again."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as exc:
            logger.exception("Failed to finalize Vibe Raising manual document upload")
            return Response(
                {"detail": f"Failed to finalize document upload: {exc}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response({"document": _serialize_manual_document(document)}, status=status.HTTP_200_OK)


class VibeRaisingManualDocumentDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, document_id):
        document, error_response = _get_accessible_manual_document_or_response(request, document_id)
        if error_response:
            return error_response

        storage_path = document.storage_path
        document.delete()
        try:
            delete_storage_object(storage_path)
        except Exception:
            logger.warning(
                "Failed to delete Vibe Raising manual document from storage",
                exc_info=True,
                extra={"document_id": str(document_id), "storage_path": storage_path},
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class VibeRaisingManualDocumentDownloadView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, document_id):
        document, error_response = _get_accessible_manual_document_or_response(request, document_id)
        if error_response:
            return error_response

        try:
            download_url = create_signed_read_url(
                document.storage_path,
                expires_in=VIBE_RAISING_SIGNED_READ_TTL,
            )
        except Exception as exc:
            logger.exception("Failed to create Vibe Raising manual document download URL")
            return Response(
                {"detail": f"Failed to create download URL: {exc}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                "downloadUrl": download_url,
                "expiresAt": (timezone.now() + VIBE_RAISING_SIGNED_READ_TTL).isoformat(),
                "document": _serialize_manual_document(document),
            },
            status=status.HTTP_200_OK,
        )


class VibeRaisingMonthlyUpdateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        domain = context["domain"]
        if not domain:
            return Response({"updates": [], "metricHistory": {}}, status=status.HTTP_200_OK)

        organization = _resolve_owned_organization(user=request.user, domain=domain)
        if organization is None:
            return Response({"updates": [], "metricHistory": {}}, status=status.HTTP_200_OK)

        draft_queryset = organization.monthly_update_drafts.published()
        audience = str(request.query_params.get("audience") or "").strip().lower().replace("-", "_")
        if audience and audience != "founder":
            try:
                draft_queryset = draft_queryset.visible_to_audience(audience)
            except ValueError:
                return Response(
                    {"detail": "audience must be founder or community."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        from startup_updates.revisions import frozen_memo
        draft_memo_pairs = [
            (draft, frozen_memo(draft, published=bool(draft.published_revision_id)))
            for draft in draft_queryset.order_by("-month", "-published_at", "-pk")
        ]
        updates = [
            _serialize_monthly_update(draft, structured_memo=memo, published=bool(draft.published_at), shared=audience in {"community", "public"})
            for draft, memo in draft_memo_pairs
        ]
        metric_history = {} if audience in {"community", "public"} else build_metric_history(
            [(draft.month, memo) for draft, memo in draft_memo_pairs]
        )
        return Response(
            {"updates": updates, "metricHistory": metric_history},
            status=status.HTTP_200_OK,
        )

    @transaction.atomic
    def post(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        if not context["domain"]:
            return Response(
                {"detail": "Add a company domain before publishing updates."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = VibeRaisingMonthlyUpdateUpsertSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        company = context["company"]
        organization, _startup_profile, _binding = _ensure_binding_for_company(
            user=request.user,
            company=company,
        )
        try:
            manual_documents = _resolve_manual_documents_for_request(
                user=request.user,
                organization=organization,
                company=company,
                document_ids=serializer.validated_data.get("manualDocumentIds") or [],
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        month_bucket = date(
            serializer.validated_data["year"],
            serializer.validated_data["month_number"],
            1,
        )

        from startup_updates.update_identity import resolve_update
        draft, created = resolve_update(
            organization, month=month_bucket,
            update_id=serializer.validated_data.get("updateId"),
            creation_key=serializer.validated_data.get("creationKey"),
            update_date=serializer.validated_data.get("updateDate"),
        )
        existing_draft = None if created else draft
        from startup_updates.evidence_contract import content_hash
        from rest_framework.utils.encoders import JSONEncoder
        import json
        creation_request_hash = content_hash(json.loads(json.dumps(serializer.validated_data, cls=JSONEncoder)))
        is_creation_request = bool(serializer.validated_data.get("creationKey") and not serializer.validated_data.get("updateId") and not serializer.validated_data.get("expectedRevision"))
        if is_creation_request and draft.current_revision_id and draft.current_revision.structured_memo.get("_creation_request_hash") == creation_request_hash:
            return Response({"update": _serialize_monthly_update(draft)}, status=status.HTTP_200_OK)
        if str(serializer.validated_data.get("expectedRevision") or "") != str(draft.current_revision_id or ""):
            from startup_updates.revisions import RevisionConflict
            raise RevisionConflict("This update has changed. Reopen it before saving your changes.")
        # Dates organise publications; existing financial evidence keeps its month.
        month_bucket = draft.month
        if "updateDate" in serializer.validated_data:
            candidate_date = serializer.validated_data["updateDate"]
            from zoneinfo import ZoneInfo
            zone = ZoneInfo(_startup_profile.reporting_timezone or "UTC")
            if draft.creation_key and candidate_date is None:
                from rest_framework.exceptions import ValidationError
                raise ValidationError({"updateDate": "Choose an update date."})
            if candidate_date and candidate_date > timezone.now().astimezone(zone).date():
                from rest_framework.exceptions import ValidationError
                raise ValidationError({"updateDate": "Choose today or an earlier date."})
            if candidate_date and candidate_date.replace(day=1) != draft.month:
                from rest_framework.exceptions import ValidationError
                raise ValidationError({"updateDate": "Keep the date within this update's reporting month."})
            draft.update_date = candidate_date
            draft.save(update_fields=["update_date"])

        display_config = serializer.validated_data.get("displayConfig")
        if display_config is None:
            # Saves that omit displayConfig (older clients, the frontend's
            # minimal-body retry) must not wipe a previously stored config,
            # since the manual memo fully replaces the existing one.
            if existing_draft:
                display_config = normalize_vibe_raising_display_config(
                    (existing_draft.structured_memo or {}).get("display_config")
                )
        financial_snapshot = serializer.validated_data.get("financialSnapshot")
        concise_analysis = serializer.validated_data.get("conciseAnalysis")
        presentation_mode = serializer.validated_data.get("presentationMode")
        if existing_draft:
            existing_memo = existing_draft.structured_memo or {}
            if financial_snapshot is None:
                financial_snapshot = _structured_memo_financial_snapshot(existing_memo)
            if concise_analysis is None:
                concise_analysis = _structured_memo_concise_analysis(existing_memo)
            if not presentation_mode:
                presentation_mode = _structured_memo_text(existing_memo, "presentation_mode", "presentationMode")
        if "audienceVisibility" in serializer.validated_data:
            audience_visibility = serializer.validated_data["audienceVisibility"]
        elif existing_draft is not None:
            audience_visibility = (existing_draft.current_revision.structured_memo.get("_audience_visibility")
                if existing_draft.current_revision_id else monthly_update_visibility(existing_draft))
        else:
            audience_visibility = normalize_audience_visibility(
                getattr(company, "default_audience_visibility", None)
            )
        structured_payload = {
            **serializer.validated_data,
            "displayConfig": display_config,
            "financialSnapshot": financial_snapshot,
            "conciseAnalysis": concise_analysis,
            "presentationMode": presentation_mode,
            "manualDocuments": [
                _serialize_manual_document_for_memo(document)
                for document in manual_documents
            ],
        }
        from startup_updates.revisions import capture_snapshot, save_revision
        Organization.objects.select_for_update().get(pk=organization.pk)
        previous_metrics = _extract_metrics(draft.current_revision.structured_memo) if draft.current_revision_id else {}
        incoming_metrics = serializer.validated_data.get("metrics") or {}
        from startup_updates.founder_metrics import snapshot_for_founder_edit, FinancialMetricEditError
        try:
            snapshot, changed_metrics = snapshot_for_founder_edit(
                organization=organization, month=month_bucket, draft=draft,
                incoming=incoming_metrics, previous=previous_metrics, capture=capture_snapshot,
            )
        except FinancialMetricEditError as exc:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({"detail": str(exc)}) from exc
        history_selection = serializer.validated_data.get("financialHistorySelection")
        financial_history_snapshot = None
        if serializer.validated_data.get("financialCandidateId"):
            from startup_updates.financial_refresh import candidate_for_save
            financial_history_snapshot = candidate_for_save(
                serializer.validated_data["financialCandidateId"], company=company, user=request.user,
                draft=draft, expected_revision=serializer.validated_data.get("expectedRevision"),
                input_sources=serializer.validated_data.get("inputSources"))
        if financial_history_snapshot is None and history_selection and history_selection.get("refresh"):
            # Explicitly refreshing the chart captures cached source evidence;
            # it never calls a provider or alters the prior approved revision.
            snapshot = capture_snapshot(organization, month_bucket)
            if changed_metrics:
                snapshot = capture_snapshot(organization, month_bucket,
                    manual_metrics=changed_metrics, base_snapshot=snapshot)
        memo = _build_manual_structured_memo(structured_payload)
        if draft.current_revision_id:
            from .update_media import preserve_omitted_update_media
            memo = preserve_omitted_update_media(
                memo, draft.current_revision.structured_memo, serializer.validated_data,
            )
        if draft.current_revision_id:
            # Agent origin, citations and retry receipts are server-owned history.
            # Presentation-only founder saves must retain them for review/retries.
            import copy
            for field in ("_agent_provenance", "_agent_sources", "_agent_requests"):
                if field in draft.current_revision.structured_memo:
                    memo[field] = copy.deepcopy(draft.current_revision.structured_memo[field])
        if "chartSelections" in serializer.validated_data:
            memo["_progress_chart_specs"] = serializer.validated_data["chartSelections"]
        if history_selection is not None:
            memo["_financial_history_selection"] = history_selection
        if is_creation_request and not draft.current_revision_id:
            memo["_creation_request_hash"] = creation_request_hash
        if draft.current_revision_id:
            # Only the server's frozen chart is eligible for reuse.
            old = draft.current_revision.structured_memo
            if "inputSources" not in serializer.validated_data and "selected_input_sources" in old:
                memo["selected_input_sources"] = list(old["selected_input_sources"])
            if "financial_snapshot" in old and not changed_metrics:
                memo["financial_snapshot"] = old["financial_snapshot"]
            else:
                memo.pop("financial_snapshot", None)
        else:
            memo.pop("financial_snapshot", None)
        from startup_updates.review_policy import manual_validation
        validation = manual_validation(
            _serialize_monthly_update(draft) if draft.current_revision_id else None,
            serializer.validated_data,
            draft.current_revision.validation if draft.current_revision_id else None,
            metrics_changed=bool(changed_metrics),
        )
        revision = save_revision(draft, memo, snapshot=snapshot,
            expected_revision=serializer.validated_data.get("expectedRevision"),
            audience="public" if "public" in audience_visibility else "community" if "community" in audience_visibility else "private",
            validation=validation, financial_history_snapshot=financial_history_snapshot)
        draft.refresh_from_db()
        draft.status = MonthlyUpdateDraftStatus.DRAFT
        draft.run = None
        # Disclosure is part of the reviewed revision, not a mutable publication flag.
        draft.save(update_fields=["status", "run", "updated_at"])

        return Response(
            {"update": _serialize_monthly_update(draft)},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class VibeRaisingDraftView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        domain = context["domain"]
        if not domain:
            return Response({"drafts": []}, status=status.HTTP_200_OK)

        organization = _resolve_owned_organization(user=request.user, domain=domain)
        if organization is None:
            return Response({"drafts": []}, status=status.HTTP_200_OK)

        from startup_updates.monthly_groups import monthly_representatives
        monthly_drafts = monthly_representatives(organization.monthly_update_drafts.all())
        drafts = [
            _serialize_monthly_update(draft)
            for draft in monthly_drafts.filter(
                Q(published_at__isnull=True) | Q(status__in=["draft", "needs_review"])
            ).order_by("-month", "-updated_at")
        ]
        return Response({"drafts": drafts}, status=status.HTTP_200_OK)


class MonthlyUpdateRewardUnavailable(APIException):
    """An approval can be retried after its points credit could not be saved."""

    status_code = 503
    default_code = "monthly_update_reward_unavailable"
    default_detail = "We couldn't credit your update points. Your approval was not saved; please try again."


class VibeRaisingMonthlyUpdatePublishView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, update_id):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        domain = context["domain"]
        if not domain:
            return Response(
                {"detail": "Add a company domain before publishing updates."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization = _resolve_owned_organization(user=request.user, domain=domain)
        if organization is None:
            return Response({"detail": "Update not found."}, status=status.HTTP_404_NOT_FOUND)

        # Match draft creation's lock order before approval locks its draft.
        from organizations.models import Organization
        Organization.objects.select_for_update().get(pk=organization.pk)
        draft = get_object_or_404(
            MonthlyUpdateDraft,
            pk=update_id,
            organization=organization,
        )
        from startup_updates.update_identity import resolve_update
        draft, _ = resolve_update(organization, month=draft.month, update_id=draft.pk)
        from startup_updates.revisions import approve_and_publish
        revision_id = request.data.get("revisionId")
        revision_hash = request.data.get("revisionHash")
        if not revision_id or not revision_hash:
            return Response({"detail": "Review the exact saved revision before publishing."}, status=409)
        try:
            visibility = normalize_audience_visibility(request.data.get("audienceVisibility"))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        if visibility not in (["just_me"], ["community"], ["public"]):
            return Response({"detail": "Choose private, community, or public visibility."}, status=400)
        newly_approved = not draft.published_at
        draft = approve_and_publish(draft, actor=request.user, revision_id=revision_id,
            revision_hash=revision_hash, audience_visibility=visibility,
            reviewed_agent_claims=request.data.get("reviewed") is True)

        from startup_updates.rewards import award_completion

        try:
            reward = award_completion(request.user, context["company"], draft, newly_approved=newly_approved)
        except Exception as exc:
            raise MonthlyUpdateRewardUnavailable() from exc
        value = _serialize_monthly_update(draft)
        value["reward"] = reward
        return Response({"update": value, "reward": reward}, status=status.HTTP_200_OK)


class VibeRaisingStartupUpdateBootstrapView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        company = context["company"]
        domain = context["domain"]
        if not domain:
            return Response(
                {
                    "state": "needs_domain",
                    "company": _serialize_company_summary(company),
                    "error": "Add a company domain before connecting Gmail.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, _startup_profile, binding = _ensure_binding_for_company(
            user=request.user,
            company=company,
        )

        return Response(
            {
                "googleConnected": bool(binding.google_connection or google_connection_for_org(request.user, organization)),
                **gmail_scope_status_payload(binding.google_connection or google_connection_for_org(request.user, organization)),
                "company": _serialize_company_summary(company),
                "binding": _serialize_binding_summary(binding),
                "oauthUrl": _build_google_oauth_url(request),
            },
            status=status.HTTP_200_OK,
        )


class VibeRaisingStartupUpdateRunView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @_connector_oauth_guarded
    def post(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        company = context["company"]
        domain = context["domain"]
        if not domain:
            return Response(
                _build_status_payload(user=request.user, company=company, domain=domain),
                status=status.HTTP_200_OK,
            )

        organization, _startup_profile, binding = _ensure_binding_for_company(
            user=request.user,
            company=company,
        )
        requested_manual_document_ids = _get_requested_manual_document_ids(request)
        manual_summary = _get_requested_manual_summary(request)
        try:
            manual_documents = _resolve_manual_documents_for_request(
                user=request.user,
                organization=organization,
                company=company,
                document_ids=requested_manual_document_ids,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        manual_document_ids = [str(document.id) for document in manual_documents]
        input_sources = _include_manual_source_if_needed(
            _get_requested_input_sources(request),
            manual_document_ids=manual_document_ids,
            manual_summary=manual_summary,
        )
        try:
            target_month = _requested_target_month_from_request(request, profile=_startup_profile)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        google_connection = google_connection_for_org(request.user, organization)
        source_warnings = {}

        existing_run = get_open_startup_update_run(
            organization=organization,
            google_connection_id=google_connection.id if google_connection else None,
            target_month=target_month,
            input_sources=input_sources,
        )
        conflicting_run = get_open_startup_update_run(
            organization=organization,
            google_connection_id=google_connection.id if google_connection else None,
            input_sources=input_sources,
        )
        if (
            existing_run is None
            and conflicting_run is not None
            and not startup_update_run_matches_target_month(conflicting_run, target_month)
        ):
            payload = _build_status_payload(user=request.user, company=company, domain=domain)
            payload["run"] = _serialize_run_summary(conflicting_run)
            payload.update(_target_month_conflict_payload(
                requested_target_month=target_month,
                active_run=conflicting_run,
            ))
            return Response(payload, status=status.HTTP_200_OK)
        if existing_run is None:
            run = create_startup_update_run(
                organization=organization,
                binding=binding,
                window_months=DEFAULT_BACKFILL_MONTHS,
                input_sources=input_sources,
                source_warnings=source_warnings,
                target_month=target_month,
                manual_document_ids=manual_document_ids,
                manual_summary=manual_summary,
            )
            dispatch_result = _dispatch_run_to_valley(run)
            if not dispatch_result:
                payload = _build_status_payload(user=request.user, company=company, domain=domain)
                payload["run"] = _serialize_run_summary(run)
                payload.update(_valley_dispatch_failure_payload(run, dispatch_result))
                return Response(payload, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        else:
            run = existing_run
            redispatch_existing = _should_dispatch_existing_run(existing_run)
            from startup_updates.revisions import RevisionConflict
            original = existing_run.run_request or {}
            if (set(original.get("input_sources", [])) != set(input_sources)
                or original.get("manual_summary", "") != manual_summary
                or sorted(original.get("manual_document_ids", [])) != sorted(manual_document_ids)):
                raise RevisionConflict("Inputs changed. Finish or cancel this generation first.")
            if redispatch_existing:
                logger.info(
                    "Re-dispatching queued startup update run to Valley",
                    extra={"run_id": run.run_id, "organization_id": organization.id},
                )
                dispatch_result = _dispatch_run_to_valley(run)
                if not dispatch_result:
                    payload = _build_status_payload(user=request.user, company=company, domain=domain)
                    payload["run"] = _serialize_run_summary(run)
                    payload.update(_valley_dispatch_failure_payload(run, dispatch_result))
                    return Response(payload, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        payload = _build_status_payload(user=request.user, company=company, domain=domain)
        payload["run"] = _serialize_run_summary(run)
        return Response(
            payload,
            status=status.HTTP_200_OK if existing_run else status.HTTP_201_CREATED,
        )


class VibeRaisingStartupUpdateStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        return Response(
            _build_status_payload(
                user=request.user,
                company=context["company"],
                domain=context["domain"],
            ),
            status=status.HTTP_200_OK,
        )


class VibeRaisingEmailDraftStartView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @_connector_oauth_guarded
    def post(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        display_config = normalize_vibe_raising_display_config(
            request.data.get("displayConfig", request.data.get("display_config")), validate_cover=True,
        )
        history_selection = None
        if "financialHistorySelection" in request.data:
            from vibe_raising.serializers import FinancialHistorySelectionField
            history_selection = FinancialHistorySelectionField().run_validation(request.data["financialHistorySelection"])
        startup_overview = None
        if "startupOverview" in request.data:
            startup_overview = request.data["startupOverview"]
            if not isinstance(startup_overview, str) or len(startup_overview) > 2000:
                return Response({"startupOverview": "Use a short text overview of at most 2000 characters."}, status=status.HTTP_400_BAD_REQUEST)
            startup_overview = startup_overview.strip()

        company = context["company"]
        domain = context["domain"]
        if not domain:
            return Response(
                _build_email_draft_payload(
                    request=request,
                    user=request.user,
                    company=company,
                    domain=domain,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, _startup_profile, binding = _ensure_binding_for_company(
            user=request.user,
            company=company,
        )
        requested_manual_document_ids = _get_requested_manual_document_ids(request)
        manual_summary = _get_requested_manual_summary(request)
        try:
            manual_documents = _resolve_manual_documents_for_request(
                user=request.user,
                organization=organization,
                company=company,
                document_ids=requested_manual_document_ids,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        manual_document_ids = [str(document.id) for document in manual_documents]
        input_sources = _include_manual_source_if_needed(
            _get_requested_input_sources(request),
            manual_document_ids=manual_document_ids,
            manual_summary=manual_summary,
        )
        try:
            target_month = _requested_target_month_from_request(request, profile=_startup_profile)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        google_connection = google_connection_for_org(request.user, organization)
        source_warnings = {}
        if "gmail" in input_sources and google_connection is not None and binding.google_connection_id != google_connection.id:
            binding.google_connection = google_connection
            binding.save(update_fields=["google_connection", "updated_at"])

        # Opt-in pre-check: probe the selected tools before anything is queued
        # and report each result. Tools that fail are left out of the draft;
        # nothing is queued only when no usable input would remain.
        source_checks = []
        if request.data.get("checkSources") is True:
            source_checks, refusal = _precheck_generation_sources(request.user, organization, input_sources,
                manual_document_ids=manual_document_ids, manual_summary=manual_summary)
            if refusal is not None:
                return refusal
        from startup_updates.update_identity import (
            default_generation_date, identity_payload, narrative_window,
            parse_generation_date, resolve_update,
        )
        from startup_updates.revisions import PulseConflict, RevisionConflict
        from startup_updates.run_queue import MAX_HELD_RUNS, hold_payload, held_run_for_update, held_runs, note_dispatched
        from rest_framework.exceptions import ValidationError
        # Queue this month behind the one drafting now instead of refusing it.
        queue_requested = request.data.get("queue") is True
        try:
            requested_id = int(request.data["updateId"]) if request.data.get("updateId") else None
        except (ValueError, TypeError):
            raise ValidationError({"updateId": "Choose a valid update."})
        requested_date = parse_generation_date(request.data, update_id=requested_id)
        requested_month = target_month

        def resolve_and_queue_run():
            # A deadlock rolls this whole attempt back and it runs again, so it
            # derives every value from the request. Only database writes and
            # read-only source lookups happen here; Valley dispatch waits for
            # the commit below and therefore happens once.
            draft, _ = resolve_update(organization, month=requested_month, update_id=requested_id,
                creation_key=request.data.get("creationKey"), update_date=requested_date)
            if str(request.data.get("expectedRevision") or "") != str(draft.current_revision_id or ""):
                raise PulseConflict(
                    "This update was saved somewhere else. Reload it, then draft again.", "pulse_draft_changed")
            update_date = requested_date
            if update_date is None:
                from zoneinfo import ZoneInfo
                reporting_zone = ZoneInfo(_startup_profile.reporting_timezone or "UTC")
                update_date = default_generation_date(
                    draft, today=timezone.now().astimezone(reporting_zone).date(),
                )
            run_month = draft.month
            period = narrative_window(organization, draft, update_date,
                requested_start=request.data.get("narrativeStart"), requested_end=request.data.get("narrativeEnd"))
            try:
                requested_audience = normalize_audience_visibility(request.data.get("audienceVisibility"))
            except ValueError as exc:
                raise ValidationError({"audienceVisibility": str(exc)}) from exc
            if requested_audience not in (["just_me"], ["community"], ["public"]):
                raise ValidationError({"audienceVisibility": "Choose private, community, or public visibility."})
            existing_run = get_open_startup_update_run(organization=organization)
            hold_behind = None
            if existing_run and str((existing_run.run_request or {}).get("update_id")) != str(draft.pk):
                if not queue_requested:
                    raise PulseConflict(
                        "Another update is being drafted. Finish or cancel that run first.", "pulse_run_in_progress")
                hold_behind = existing_run.run_id
                existing_run = held_run_for_update(organization, draft.pk)
                if existing_run is None and len(held_runs(organization)) >= MAX_HELD_RUNS:
                    raise PulseConflict(
                        "You have queued as many months as MLAI can hold. Wait for one to finish.", "pulse_queue_full")
            force = str(request.data.get("forceRegenerate") or request.data.get("force_regenerate") or "").strip().lower() in {"1", "true", "yes"}
            if existing_run and force:
                cancel_startup_update_run(run_id=existing_run.run_id, organization=organization,
                    binding_id=binding.id, google_connection_id=google_connection.id if google_connection else None,
                    cancelled_by_user_id=request.user.id)
                existing_run = None
                draft.refresh_from_db()
            redispatch_existing = False
            if existing_run:
                if history_selection is not None and (existing_run.run_request or {}).get("financial_history_selection") != history_selection:
                    raise PulseConflict("Financial sharing choices changed. Finish or cancel the current generation before starting again.", "pulse_inputs_changed")
                if startup_overview is not None and (existing_run.run_request or {}).get("startup_overview") != startup_overview:
                    raise PulseConflict("This run uses a different startup overview. Finish or cancel it before generating again.", "pulse_inputs_changed")
                from startup_updates.activity_scope import run_uses_month_scope
                if not run_uses_month_scope(existing_run.run_request or {}):
                    raise PulseConflict("This draft was started with an older source period. Cancel it and generate the monthly update again.", "pulse_inputs_changed")
                # Refreshing source context advances updated_at; retain the
                # stale-queue decision from before that write on this attempt.
                redispatch_existing = _should_dispatch_existing_run(existing_run)
                original = existing_run.run_request or {}
                if (set(original.get("input_sources", [])) != set(input_sources)
                    or sorted(original.get("manual_document_ids", [])) != sorted(manual_document_ids)
                    or original.get("manual_summary", "") != manual_summary
                    or original.get("audience_visibility", ["just_me"]) != requested_audience):
                    raise PulseConflict("The selected sources or input changed. Finish or cancel this generation first.", "pulse_inputs_changed")
            if not existing_run:
                draft.update_date = update_date
                draft.save(update_fields=["update_date"])
            run = existing_run or create_startup_update_run(organization=organization, binding=binding,
                input_sources=input_sources, source_warnings=source_warnings, target_month=run_month,
                manual_document_ids=manual_document_ids, manual_summary=manual_summary,
                force_regenerate=force, update_draft=draft, narrative_period=period,
                automatic_source_scope=bool(getattr(self, "automatic_source_scope", False)),
                audience_visibility=requested_audience,
                cover_image=(display_config or {}).get("cover_image"),
                financial_history_selection=history_selection, startup_overview=startup_overview)
            if hold_behind and not existing_run:
                run.run_request = {**(run.run_request or {}), "pulse_queue": hold_payload(hold_behind)}
                run.save(update_fields=["run_request", "updated_at"])
            held = bool(hold_behind)
            return draft, run, existing_run, run_month, redispatch_existing and not held, held

        draft, run, existing_run, target_month, redispatch_existing, held = run_in_retryable_transaction(
            resolve_and_queue_run, label="startup_update_draft_start",
        )
        start_delayed = False
        if (not existing_run and not held) or redispatch_existing:
            dispatch_result = _dispatch_run_to_valley(run)
            note_dispatched(run)
            # The run and update are saved. Report the delay instead of an
            # error: the run self-heals on the next status poll, and Valley's
            # watchdog picks it up within a few minutes.
            start_delayed = not dispatch_result
        payload = _build_email_draft_payload(request=request, user=request.user, company=company,
            domain=domain, run_id=run.run_id, target_month=target_month)
        payload.update(identity_payload(draft))
        payload["narrativePeriod"] = (run.run_request or {}).get("narrative_period")
        payload["sourceChecks"] = source_checks
        payload["queued"] = held
        if start_delayed:
            payload["code"] = "pulse_start_delayed"
            payload["startDelayed"] = True
            return Response(payload, status=status.HTTP_202_ACCEPTED)
        return Response(payload, status=200 if existing_run else 201)



class VibeRaisingEmailDraftStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, run_id: Optional[str] = None):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        requested_run_id = run_id or str(request.query_params.get("run_id") or "").strip() or None
        return Response(
            _build_email_draft_payload(
                request=request,
                user=request.user,
                company=context["company"],
                domain=context["domain"],
                run_id=requested_run_id,
                progress_only=request.query_params.get("view") == "progress",
            ),
            status=status.HTTP_200_OK,
        )


class VibeRaisingEmailDraftActiveRunView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        domain = context["domain"]
        if not domain:
            return Response(None, status=status.HTTP_200_OK)

        organization = _resolve_owned_organization(user=request.user, domain=domain)
        # Same rule as the start check: any open run for the startup counts,
        # whichever Gmail connection it was started with.
        open_run = (
            get_open_startup_update_run(organization=organization)
            if organization is not None
            else None
        )
        if open_run is None or open_run.status not in OPEN_RUN_STATUSES:
            return Response(None, status=status.HTTP_200_OK)

        return Response(
            _build_email_draft_payload(
                request=request,
                user=request.user,
                company=context["company"],
                domain=domain,
                run_id=open_run.run_id,
                progress_only=request.query_params.get("view") == "progress",
            ),
            status=status.HTTP_200_OK,
        )


class VibeRaisingEmailDraftCancelView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, run_id: str):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        company = context["company"]
        domain = context["domain"]
        if not domain:
            return Response(
                {"error": "Add a company domain before cancelling Gmail draft generation."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, _startup_profile, binding = _ensure_binding_for_company(
            user=request.user,
            company=company,
        )
        google_connection = google_connection_for_org(request.user, organization)
        google_connection_id = getattr(google_connection, "id", None) or binding.google_connection_id

        try:
            cancel_result = cancel_startup_update_run(
                run_id=run_id,
                organization=organization,
                binding_id=binding.id,
                google_connection_id=google_connection_id,
                cancelled_by_user_id=request.user.id,
            )
        except ContentFactoryRun.DoesNotExist:
            return Response({"error": "Run not found."}, status=status.HTTP_404_NOT_FOUND)
        except PermissionError:
            return Response({"error": "Run not found."}, status=status.HTTP_404_NOT_FOUND)

        run = cancel_result["run"]
        cleanup = cancel_result["cleanup"]
        revoke_payload = {
            "revoke_requested": False,
            "revoke_succeeded": False,
            "revoked_job_ids": [],
            "missing_job_ids": [],
        }
        if cancel_result["cancel_applied"]:
            revoke_payload = cancel_valley_run(run.run_id)
            from startup_updates.run_queue import promote_after_run_ended
            promote_after_run_ended(run)

        return Response(
            {
                "run_id": run.run_id,
                "status": run.status,
                "terminal_state": run.status if run.status in {
                    ContentFactoryRunStatus.COMPLETED,
                    ContentFactoryRunStatus.CANCELLED,
                } else None,
                "cancel_applied": bool(cancel_result["cancel_applied"]),
                "cleanup": cleanup,
                "revoke_requested": bool(revoke_payload.get("revoke_requested")),
                "revoke_succeeded": bool(revoke_payload.get("revoke_succeeded")),
                "revoked_job_ids": list(revoke_payload.get("revoked_job_ids") or []),
                "missing_job_ids": list(revoke_payload.get("missing_job_ids") or []),
            },
            status=status.HTTP_200_OK,
        )


class VibeRaisingEmailDraftResultsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, run_id: Optional[str] = None):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        requested_run_id = run_id or str(request.query_params.get("run_id") or "").strip() or None
        payload = _build_email_draft_results_payload(
            request=request,
            user=request.user,
            company=context["company"],
            domain=context["domain"],
            run_id=requested_run_id,
        )
        if not payload.get("draft"):
            return Response(
                {"error": "Draft results are not available yet."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(payload, status=status.HTTP_200_OK)


class VibeRaisingEmailDraftLatestView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        context, error_response = _get_founder_company_context_or_response(request)
        if error_response:
            return error_response

        return Response(
            _build_email_draft_payload(
                request=request,
                user=request.user,
                company=context["company"],
                domain=context["domain"],
            ),
            status=status.HTTP_200_OK,
        )


class VibeRaisingBusinessHealthView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from startup_updates.revisions import capture_snapshot
        from startup_updates.evidence_contract import health_assessment
        context, error = _get_founder_company_context_or_response(request)
        if error:
            return error
        organization, profile, _ = _ensure_binding_for_company(user=request.user, company=context["company"])
        draft = MonthlyUpdateDraft.objects.filter(organization=organization, current_revision__isnull=False).order_by("-month").first()
        # Health is the same evidence version as the latest saved update.
        if draft:
            snapshot = draft.current_revision.snapshot
            health = health_assessment(snapshot.payload)
        else:
            health = {"summary": "Create an update to capture your first evidence snapshot.", "metrics": [], "attention": [], "period": None}
        from startup_updates.financial_history import DISPLAY_KEY, normalize_display
        display = normalize_display((profile.progress_configuration or {}).get(DISPLAY_KEY))
        charted = MonthlyUpdateDraft.objects.filter(organization=organization, published_revision__isnull=False,
            published_revision__structured_memo__financial_history__enabled=True).count()
        return Response({**health, "configuration": {"timezone": profile.reporting_timezone,
            "currency": profile.default_currency, "version": profile.reporting_config_version, "metricDefinitions": profile.kpi_definitions,
            "financialBasis": display["basis"], "stripeInXero": display["stripeInXero"],
            "publishedUpdatesWithFinancials": charted}})

    @transaction.atomic
    def post(self, request):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        context, error = _get_founder_company_context_or_response(request)
        if error:
            return error
        organization, profile, _ = _ensure_binding_for_company(user=request.user, company=context["company"])
        profile = StartupProfile.objects.select_for_update().get(pk=profile.pk)
        from startup_updates.financial_history import BASES, DISPLAY_KEY, normalize_display
        display = normalize_display((profile.progress_configuration or {}).get(DISPLAY_KEY))
        if "financialBasis" in request.data:
            if request.data["financialBasis"] not in BASES:
                return Response({"detail": "Choose cash or accrual for financial charts."}, status=400)
            display["basis"] = request.data["financialBasis"]
        if "stripeInXero" in request.data:
            if type(request.data["stripeInXero"]) is not bool:
                return Response({"detail": "Say whether Stripe payouts are recorded in Xero."}, status=400)
            display["stripeInXero"] = request.data["stripeInXero"]
        if "financialBasis" in request.data or "stripeInXero" in request.data:
            # Chart settings apply when each chart is read, so they never
            # invalidate an in-flight refresh or bump the reporting version.
            profile.progress_configuration = {**(profile.progress_configuration or {}), DISPLAY_KEY: display}
            profile.save(update_fields=["progress_configuration", "updated_at"])
            if not {"timezone", "currency", "metricDefinitions", "metricLabel"} & set(request.data):
                return Response({"saved": True, "version": profile.reporting_config_version,
                    "financialBasis": display["basis"], "stripeInXero": display["stripeInXero"]})
        timezone_name = str(request.data.get("timezone", profile.reporting_timezone))
        currency = str(request.data.get("currency", profile.default_currency)).upper()
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            return Response({"detail": "Use an IANA reporting timezone."}, status=400)
        if len(currency) != 3 or not currency.isalpha():
            return Response({"detail": "Use a three-letter currency code."}, status=400)
        definitions = request.data.get("metricDefinitions", profile.kpi_definitions)
        if not isinstance(definitions, list) or any(not isinstance(item, dict) for item in definitions):
            return Response({"detail": "Metric definitions must be a list of objects."}, status=400)
        if request.data.get("metricLabel"):
            label = str(request.data["metricLabel"]).strip()[:100]
            key = "custom_" + slugify(label).replace("-", "_")[:55]
            definition = str(request.data.get("metricDefinition") or "").strip()
            if not definition:
                return Response({"detail": "Explain how this metric is measured."}, status=400)
            definitions = [item for item in definitions if item.get("key") != key] + [{"key": key, "label": label, "definition": definition, "version": profile.reporting_config_version + 1}]

        if any(not isinstance(item.get(field), str) or not item[field].strip()
               for item in definitions for field in ("key", "label", "definition")):
            return Response({"detail": "Metric definitions require key, label and definition."}, status=400)
        import re
        if any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,63}", item["key"]) for item in definitions) or len({item["key"] for item in definitions}) != len(definitions):
            return Response({"detail": "Metric keys must be unique identifiers of at most 64 characters."}, status=400)
        if any(item["key"] == "revenue" for item in definitions):
            return Response({"detail": "Revenue uses the system financial definition."}, status=400)
        profile.reporting_timezone, profile.default_currency, profile.kpi_definitions = timezone_name, currency, definitions
        profile.reporting_config_version += 1
        profile.save(update_fields=["reporting_timezone", "default_currency", "kpi_definitions", "reporting_config_version", "updated_at"])
        return Response({"saved": True, "version": profile.reporting_config_version})
