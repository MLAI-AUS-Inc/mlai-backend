from integrations.services.source_accounts import google_connection_for_binding

from integrations.services.slack_source_privacy import slack_source_queryset
import logging
import time
from datetime import date, datetime, timedelta, timezone as dt_timezone
from functools import wraps
from typing import Any, Optional, Tuple

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import OperationalError, transaction
from django.db.models import Exists, F, OuterRef, Q, Window
from django.db.models.functions import Length, RowNumber, Substr
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_datetime
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

logger = logging.getLogger(__name__)

from integrations import http_client as requests
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus, ContentFactoryStepStatus
from core.permissions import HasRooApiKey
from startup_updates.serializers import (
    ClassificationResultsSerializer,
    CurationResultsSerializer,
    DraftResultsSerializer,
    ExtractionResultsSerializer,
    LinearClassificationResultsSerializer,
    LinearExtractionResultsSerializer,
    GoogleAnalyticsClassificationResultsSerializer,
    GoogleAnalyticsExtractionResultsSerializer,
    NotionClassificationResultsSerializer,
    NotionExtractionResultsSerializer,
    SlackClassificationResultsSerializer,
    SlackExtractionResultsSerializer,
    StartupProfileUpsertSerializer,
    StartupUpdateBatchQuerySerializer,
    StartupUpdateIngestSerializer,
    StartupUpdateRunCreateSerializer,
    StartupUpdateThreadHydrationSerializer,
)
from integrations.models import (
    ExternalServiceConnection,
    ExternalServiceConnectionStatus,
    ExternalServiceProvider,
    GoogleConnection,
)
from startup_updates.models import (
    ArtifactProcessingStatus,
    GmailAttachmentArtifact,
    GmailMessageArtifact,
    GmailRelevanceLabel,
    GmailSyncCursor,
    GmailThreadArtifact,
    LinearProjectArtifact,
    LinearProjectSelection,
    SlackChannelSelection,
    SlackMessageArtifact,
    SlackThreadArtifact,
    MonthlyUpdateDraft,
    StartupMetricObservation,
    StartupEvent,
    UserStartupBinding,
)
from startup_updates.metric_catalog import (
    startup_update_metric_key,
    startup_update_metric_label,
)
from vibe_raising.audience_visibility import monthly_update_visibility
from integrations.services.external_connectors import (
    ConnectorConfigurationError,
    ConnectorOAuthError,
    ConnectorRateLimitError,
    _lock_slack_connection_authority,
    _slack_connection_authority,
    google_connection_for_org,
    sync_linear_connection_page,
    sync_slack_connection_page,
)
from integrations.services.gmail import (
    default_backfill_window,
    ensure_thread_attachments_hydrated,
    hydrate_thread_artifact,
    is_gmail_insufficient_permissions_error,
    StaleHistoryCursorError,
    six_month_backfill_window,
    sync_history_metadata_page,
    sync_message_metadata_page,
)
from integrations.services.gmail_scopes import (
    GMAIL_INSUFFICIENT_SCOPE_CODE,
    GMAIL_RECONNECT_WARNING,
    gmail_scope_status_payload,
    has_gmail_read_scope,
)
from startup_updates.activity_scope import run_activity_period, activity_window, message_in_activity_window, require_month_source_contract
from startup_updates.services import (
    DEFAULT_BACKFILL_MONTHS,
    OPEN_RUN_STATUSES,
    RUN_STEP_ORDER,
    STARTUP_UPDATE_WORKFLOW,
    HIGH_SIGNAL_TERMS,
    bind_user_to_startup,
    build_cancel_backup_for_draft,
    build_cancel_backup_for_event,
    build_cancel_backup_for_metric,
    build_timeline_payload,
    cancel_startup_update_run,
    apply_slack_profile_scoring,
    compact_gmail_thread_bundle,
    compact_linear_project_bundle,
    compact_slack_thread_bundle,
    coerce_startup_update_sources_for_gmail_scope,
    create_startup_update_run,
    DEFAULT_MAX_SOURCE_THREADS,
    get_default_binding_for_domain,
    get_open_startup_update_run,
    get_startup_update_run_cancel_backups,
    get_startup_update_run_google_connection_id,
    get_startup_update_run_target_month,
    gmail_required_for_sources,
    latest_external_connection_for_startup,
    merge_luma_metrics_into_structured_memo,
    merge_xero_metrics_into_structured_memo,
    normalize_startup_update_input_sources,
    parse_startup_update_target_month,
    pin_startup_update_run_connection,
    record_valley_dispatch_result,
    resolve_or_create_profile,
    seed_startup_profile,
    set_startup_update_run_cancel_backups,
    startup_update_run_matches_target_month,
    upsert_monthly_update_draft,
)
from startup_updates.slack_lineage import (
    SlackRunAuthority,
    pin_slack_run_authority,
    slack_run_authority_for_connection,
    slack_run_authority_from_request,
    slack_run_authority_is_present,
    slack_thread_public_id_matches_authority,
)
from integrations.services.valley_harness import notify_valley_run_created
from integrations.services.google_analytics import (
    apply_classification_results as ga_apply_classification_results,
    build_classification_batch as ga_build_classification_batch,
    build_extraction_batch as ga_build_extraction_batch,
    get_ga_run_store,
    resolve_google_analytics_connection_for_run,
    run_google_analytics_backfill,
    save_ga_run_store,
)
from integrations.utils import normalize_domain

User = get_user_model()

EMAIL_DRAFT_DISPLAY_STAGES = {
    "profile_resolution": "Preparing company context",
    "gmail_backfill": "Scanning recent Gmail messages",
    "relevance_classification": "Finding investor-relevant updates",
    "thread_hydration": "Pulling full thread context",
    "event_extraction": "Extracting metrics and highlights",
    "slack_backfill": "Scanning selected Slack channels",
    "slack_relevance_classification": "Filtering Slack highlights",
    "slack_event_extraction": "Extracting Slack highlights",
    "linear_backfill": "Scanning recently active Linear projects",
    "linear_relevance_classification": "Filtering Linear project context",
    "linear_event_extraction": "Extracting Linear project highlights",
    "notion_backfill": "Scanning selected Notion workspace",
    "notion_relevance_classification": "Filtering Notion workspace context",
    "notion_event_extraction": "Extracting Notion highlights",
    "google_analytics_backfill": "Pulling Google Analytics reports",
    "google_analytics_relevance_classification": "Filtering Google Analytics signal",
    "google_analytics_event_extraction": "Extracting Google Analytics metrics",
    "timeline_merge": "Building timeline",
    "reconciliation_enrichment": "Preparing transaction reconciliation context",
    "candidate_curation": "Choosing update-worthy candidates",
    "founder_review": "Preparing founder review",
    "draft_generation": "Drafting monthly updates",
    "groundedness_review": "Final review",
}
UPDATE_WORTHY_RELEVANCE_LABELS = [
    GmailRelevanceLabel.UPDATE_WORTHY,
    GmailRelevanceLabel.RELEVANT,
]
EXTRACTABLE_RELEVANCE_LABELS = [
    GmailRelevanceLabel.UPDATE_WORTHY,
    GmailRelevanceLabel.RELEVANT,
    GmailRelevanceLabel.AMBIGUOUS,
]


def classified_needs_thread_context(item):
    """Hydrate and extract every email the classifier kept, not only some.

    Hydration and extraction only consider messages with this flag. The model
    was never told what the flag means, so a confident "update_worthy" result
    often arrived with it unset and the email silently never reached the draft.
    """
    return bool(item.get("needs_thread_context")) or item.get("relevance_label") in EXTRACTABLE_RELEVANCE_LABELS
VALLEY_META_KEY = "_valley_meta"
TRANSIENT_SQLITE_LOCK_MARKERS = (
    "database is locked",
    "database table is locked",
    "database schema is locked",
)
QUEUED_REDISPATCH_AFTER = timedelta(seconds=30)


def _is_transient_sqlite_lock(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in TRANSIENT_SQLITE_LOCK_MARKERS)


def _should_dispatch_existing_run(run) -> bool:
    if not bool(run) or run.status != ContentFactoryRunStatus.QUEUED:
        return False
    result_payload = run.result if isinstance(run.result, dict) else {}
    meta = result_payload.get(VALLEY_META_KEY) if isinstance(result_payload, dict) else {}
    if isinstance(meta, dict) and meta.get("dispatch_status") == "failed":
        return True
    return bool(run.updated_at) and run.updated_at <= timezone.now() - QUEUED_REDISPATCH_AFTER


def _valley_dispatch_failure_payload(run, dispatch_result) -> dict:
    return {
        "run_id": run.run_id,
        "error": "valley_dispatch_failed",
        "retryable": True,
        "message": "The startup update run was saved, but Valley could not be reached. Check Valley connectivity and retry.",
        "valley_dispatch": {
            "status": "failed",
            "failure_kind": str(getattr(dispatch_result, "failure_kind", "") or "unknown"),
            "status_code": getattr(dispatch_result, "status_code", None),
            "detail": str(getattr(dispatch_result, "detail", "") or "")[:300],
        },
    }


def _dispatch_run_to_valley(run):
    dispatch_result = notify_valley_run_created(run.run_id)
    record_valley_dispatch_result(run, dispatch_result)
    return dispatch_result


def _serialize_profile(profile) -> dict:
    return {
        "organization_id": profile.organization_id,
        "domain": profile.organization.domain,
        "company_aliases": profile.company_aliases,
        "domain_aliases": profile.domain_aliases,
        "product_names": profile.product_names,
        "founder_names": profile.founder_names,
        "team_names": profile.team_names,
        "investor_names": profile.investor_names,
        "investor_domains": profile.investor_domains,
        "competitor_names": profile.competitor_names,
        "competitor_domains": profile.competitor_domains,
        "customer_names": profile.customer_names,
        "customer_domains": profile.customer_domains,
        "prospect_names": profile.prospect_names,
        "prospect_domains": profile.prospect_domains,
        "positive_keywords": profile.positive_keywords,
        "negative_keywords": profile.negative_keywords,
        "kpi_definitions": profile.kpi_definitions,
        "default_currency": profile.default_currency,
        "stage": profile.stage,
        "organization_kind": profile.organization_kind,
        "organizationKind": profile.organization_kind,
        "notes": profile.notes,
        "created_at": profile.created_at.isoformat(),
        "updated_at": profile.updated_at.isoformat(),
    }


def _serialize_binding(binding) -> dict:
    return {
        "id": binding.id,
        "user_id": binding.user_id,
        "organization_id": binding.organization_id,
        "google_connection_id": binding.google_connection_id,
        "role": binding.role,
        "is_default_for_gmail": binding.is_default_for_gmail,
    }


def _serialize_run(run, request) -> dict:
    return {
        "run_id": run.run_id,
        "workflow": run.workflow,
        "domain": run.domain,
        "status": run.status,
        "current_step": run.current_step,
        "run_request": run.run_request or {},
        "step_order": run.step_order or [],
        "status_url": request.build_absolute_uri(
            reverse("content_factory_run", kwargs={"run_id": run.run_id})
        ),
    }


def _serialize_open_run(run) -> dict:
    return {
        "run_id": run.run_id,
        "workflow": run.workflow,
        "domain": run.domain,
        "status": run.status,
        "current_step": run.current_step,
        "run_request": run.run_request or {},
        "result": run.result or {},
        "step_order": run.step_order or [],
        "step_states": {},
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
    }


def _serialize_attachment(attachment) -> dict:
    return {
        "id": attachment.id,
        "filename": attachment.filename,
        "mime_type": attachment.mime_type,
        "part_id": attachment.part_id,
        "gmail_attachment_id": attachment.gmail_attachment_id,
        "size_bytes": attachment.size_bytes,
        "is_inline": attachment.is_inline,
        "raw_content_base64": attachment.raw_content_base64,
        "extracted_text": attachment.extracted_text,
        "extraction_status": attachment.extraction_status,
        "parse_notes": attachment.parse_notes,
        "last_error": attachment.last_error,
        "metadata": attachment.metadata or {},
    }


def _serialize_draft(draft, *, include_revision=True) -> dict:
    from startup_updates.revisions import revision_payload
    from startup_updates.update_identity import identity_payload
    audience_visibility = monthly_update_visibility(draft)
    published_at = draft.published_at.isoformat() if draft.published_at else None
    return {
        "id": draft.id,
        **identity_payload(draft, draft.current_revision.structured_memo if draft.current_revision_id else None),
        **(revision_payload(draft.current_revision) if include_revision and draft.current_revision_id else {}),
        "organization_id": draft.organization_id,
        "month": draft.month.isoformat(),
        "status": draft.status,
        "title": draft.title,
        "model_name": draft.model_name,
        "groundedness_status": draft.groundedness_status,
        "structured_memo": draft.structured_memo or {},
        "rendered_markdown": draft.rendered_markdown,
        "evidence_event_ids": draft.evidence_event_ids or [],
        "evidence_metric_ids": draft.evidence_metric_ids or [],
        "carry_forward_event_ids": draft.carry_forward_event_ids or [],
        "groundedness_notes": draft.groundedness_notes or "",
        "audience_visibility": audience_visibility,
        "audienceVisibility": audience_visibility,
        "published_at": published_at,
        "publishedAt": published_at,
        "created_at": draft.created_at.isoformat(),
        "updated_at": draft.updated_at.isoformat(),
    }


def _serialize_event(event) -> dict:
    return {
        "id": event.id,
        "canonical_key": event.canonical_key,
        "event_type": event.event_type,
        "title": event.title,
        "summary": event.summary,
        "event_date": event.event_date.isoformat() if event.event_date else None,
        "month_bucket": event.month_bucket.isoformat(),
        "date_precision": event.date_precision,
        "sentiment": event.sentiment,
        "investor_importance": event.investor_importance,
        "quantitative_facts": event.quantitative_facts or [],
        "evidence_message_ids": event.evidence_message_ids or [],
        "evidence_attachment_ids": event.evidence_attachment_ids or [],
        "source_thread_ids": event.source_thread_ids or [],
        "confidence": event.confidence,
        "status": event.status,
        "needs_review": event.needs_review,
        "merge_notes": event.merge_notes or "",
    }


def _serialize_metric(metric) -> dict:
    return {
        "id": metric.id,
        "metric_key": metric.metric_key,
        "metric_name": metric.metric_name,
        "value_text": metric.value_text,
        "value_number": str(metric.value_number) if metric.value_number is not None else None,
        "unit": metric.unit,
        "observed_at": metric.observed_at.isoformat() if metric.observed_at else None,
        "period_month": metric.period_month.isoformat(),
        "confidence": metric.confidence,
        "evidence_message_ids": metric.evidence_message_ids or [],
        "evidence_attachment_ids": metric.evidence_attachment_ids or [],
        "source_provider": metric.source_provider or "",
        "source_record_ids": metric.source_record_ids or [],
        "source_metadata": metric.source_metadata or {},
        "summary": metric.summary or "",
    }


def _parse_optional_int(value) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _input_sources_from_query_params(query_params) -> Optional[list[str]]:
    raw_values = [
        *query_params.getlist("inputSources"),
        *query_params.getlist("input_sources"),
    ]
    if not raw_values:
        return None
    values = []
    for raw_value in raw_values:
        values.extend(str(raw_value or "").replace(",", " ").split())
    return normalize_startup_update_input_sources(values)


def _get_run_result_payload(run: ContentFactoryRun) -> dict:
    payload = run.result or {}
    return payload if isinstance(payload, dict) else {}


def _get_run_meta(run: ContentFactoryRun) -> dict:
    meta = _get_run_result_payload(run).get(VALLEY_META_KEY) or {}
    return meta if isinstance(meta, dict) else {}


def _cancelled_run_response(run: ContentFactoryRun) -> Response:
    return Response(
        {
            "error": "run_cancelled",
            "detail": "This startup update run was cancelled and cannot accept more workflow writes.",
            "run_id": run.run_id,
            "status": run.status,
        },
        status=status.HTTP_409_CONFLICT,
    )


def _reject_if_run_cancelled(run: ContentFactoryRun) -> Optional[Response]:
    if run.status == ContentFactoryRunStatus.CANCELLED:
        return _cancelled_run_response(run)
    return None


def _backup_draft_if_needed(run: ContentFactoryRun, draft: MonthlyUpdateDraft, backups: dict) -> bool:
    if draft.run_id == run.run_id:
        return False

    draft_backups = dict((backups or {}).get("drafts") or {})
    draft_key = f"update:{draft.pk}" if draft.creation_key else draft.month.isoformat()
    if draft_key in draft_backups:
        return False

    draft_backups[draft_key] = build_cancel_backup_for_draft(draft)
    backups["drafts"] = draft_backups
    return True


def _backup_event_if_needed(run: ContentFactoryRun, event: StartupEvent, backups: dict) -> bool:
    if event.run_id == run.run_id:
        return False

    event_backups = dict((backups or {}).get("events") or {})
    event_key = event.canonical_key
    if event_key in event_backups:
        return False

    event_backups[event_key] = build_cancel_backup_for_event(event)
    backups["events"] = event_backups
    return True


def _backup_metric_if_needed(run: ContentFactoryRun, metric: StartupMetricObservation, backups: dict) -> bool:
    if metric.run_id == run.run_id:
        return False

    metric_backups = dict((backups or {}).get("metrics") or {})
    metric_key = "|".join(
        [
            str(metric.source_thread_id or ""),
            metric.metric_key,
            metric.period_month.isoformat(),
            metric.value_text,
        ]
    )
    if metric_key in metric_backups:
        return False

    metric_backups[metric_key] = build_cancel_backup_for_metric(metric)
    backups["metrics"] = metric_backups
    return True


def _get_run_generated_draft_months(run: ContentFactoryRun) -> list[str]:
    raw_months = (
        _get_run_result_payload(run).get("generated_draft_months")
        or (run.run_request or {}).get("draft_months")
        or []
    )
    if not isinstance(raw_months, (list, tuple)):
        return []

    months: list[str] = []
    for item in raw_months:
        text = str(item or "").strip()
        if text:
            months.append(text)
    return months


def _get_email_draft_display_stage(current_step: Optional[str]) -> str:
    step_key = str(current_step or "").strip() or RUN_STEP_ORDER[0]
    return EMAIL_DRAFT_DISPLAY_STAGES.get(step_key, "Preparing company context")


def _count_completed_run_steps(run: ContentFactoryRun, step_statuses) -> Tuple[int, int]:
    ordered_steps = list(run.step_order or RUN_STEP_ORDER)
    if not ordered_steps:
        return 0, 0

    completed_count = 0
    for step_key in ordered_steps:
        if step_statuses.get(step_key) in {
            ContentFactoryStepStatus.COMPLETED,
            ContentFactoryStepStatus.SKIPPED,
        }:
            completed_count += 1

    if run.status == ContentFactoryRunStatus.COMPLETED:
        completed_count = len(ordered_steps)

    return completed_count, len(ordered_steps)


def _serialize_run_progress(run: ContentFactoryRun) -> dict:
    from startup_updates.execution import blocked_by_checkpoint_size
    from startup_updates.stage_progress import stage_progress_marker

    steps = {step.step_key: step for step in run.steps.all()}
    completed_steps, total_steps = _count_completed_run_steps(run, {key: step.status for key, step in steps.items()})
    current = steps.get(run.current_step)
    marker = stage_progress_marker(current.artifacts) if current else None
    token = _get_run_result_payload(run).get("_pulse_execution", {}).get("token")
    stage_progress = {}
    if marker and token and marker.get("execution") == str(token):
        stage_progress = {"stage_progress": {key: marker.get(key) for key in ("completed", "total", "unit", "observed_at")}}
    target_month = get_startup_update_run_target_month(run)
    size_stopped = blocked_by_checkpoint_size(run)
    visible_status = ContentFactoryRunStatus.FAILED if size_stopped else run.status
    return {
        **stage_progress,
        "run_id": run.run_id,
        "status": visible_status,
        "current_step": run.current_step,
        "completed_steps": completed_steps,
        "total_steps": total_steps,
        "display_stage": _get_email_draft_display_stage(run.current_step),
        "last_heartbeat_at": _get_run_meta(run).get("last_heartbeat_at"),
        "can_retry": run.resume_available if size_stopped else run.status in {
            ContentFactoryRunStatus.FAILED,
            ContentFactoryRunStatus.DENIED,
        },
        "terminal_state": (
            visible_status
            if visible_status in {
                ContentFactoryRunStatus.COMPLETED,
                ContentFactoryRunStatus.FAILED,
                ContentFactoryRunStatus.DENIED,
                ContentFactoryRunStatus.CANCELLED,
            }
            else None
        ),
        "generated_draft_months": _get_run_generated_draft_months(run),
        "target_month": target_month.isoformat() if target_month else None,
    }


def _normalize_text_list(value) -> list[str]:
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
        items: list[str] = []
        for item in value:
            items.extend(_normalize_text_list(item))
        return items

    text = str(value).strip()
    return [text] if text else []


def _join_text_items(value) -> str:
    items = _normalize_text_list(value)
    if not items:
        return ""

    text = ". ".join(item.rstrip(". ") for item in items if item.strip())
    text = text.strip()
    if text and text[-1].isalnum():
        text += "."
    return text


def _join_text_items_with_newlines(value) -> str:
    items = _normalize_text_list(value)
    return "\n".join(item.strip() for item in items if item.strip())


def _join_named_sections(structured_memo, sections) -> str:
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


def _metric_key_from_label(label) -> Optional[str]:
    return startup_update_metric_key(label)


def _normalize_metric_value(value) -> Optional[str]:
    if value is None:
        return None

    text = str(value).strip()
    return text or None


def _extract_form_metrics(structured_memo) -> dict:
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


def _extract_metric_suggestions(structured_memo) -> list[dict]:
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


def _structured_memo_section_text(structured_memo, key: str) -> str:
    return _join_text_items_with_newlines((structured_memo or {}).get(key))


def _structured_memo_financial_snapshot(structured_memo) -> Optional[dict]:
    value = (structured_memo or {}).get("financial_snapshot") or (structured_memo or {}).get("financialSnapshot")
    return value if isinstance(value, dict) else None


def _structured_memo_concise_analysis(structured_memo) -> Optional[dict]:
    value = (structured_memo or {}).get("concise_analysis") or (structured_memo or {}).get("conciseAnalysis")
    return value if isinstance(value, dict) else None


def _structured_memo_with_xero_metrics(draft):
    # Historical values must never be replaced during a read.
    from startup_updates.revisions import frozen_memo
    return frozen_memo(draft)


def _serialize_draft_for_editor(draft) -> dict:
    structured_memo = _structured_memo_with_xero_metrics(draft)
    month_value = draft.month
    from startup_updates.revisions import revision_payload
    revision = getattr(draft, "current_revision", None)
    from startup_updates.update_identity import identity_payload
    return {
        **identity_payload(draft, structured_memo),
        **(revision_payload(revision, include_evidence=False) if revision else {}),
        "summary": str(structured_memo.get("summary") or structured_memo.get("topline") or ""),
        "reportingPeriod": structured_memo.get("reporting_period"),
        "evidenceWarnings": structured_memo.get("evidence_warnings", []),
        "metricEvidence": {item.get("metric_key"): {key: item.get(key) for key in ("quality", "source_provider", "basis", "limitations")} for item in structured_memo.get("kpi_snapshot", []) if isinstance(item, dict)},
        "month": month_value.strftime("%B"),
        "year": month_value.year,
        **({"startupOverview": str(structured_memo.get("startupOverview") or "")}
           if "startupOverview" in structured_memo else {}),
        "highlights": _join_named_sections(structured_memo, _HIGHLIGHT_SECTIONS),
        "challenges": _join_text_items_with_newlines(structured_memo.get("lowlights")),
        "asks": _join_named_sections(structured_memo, [
            ("", "asks"),
        ]),
        "learnings": _structured_memo_section_text(structured_memo, "learnings"),
        "next30Days": _structured_memo_section_text(structured_memo, "next_30_days"),
        "coverImage": structured_memo.get("cover_image"),
        "metrics": _extract_form_metrics(structured_memo),
        "metricSuggestions": _extract_metric_suggestions(structured_memo),
        "financialSnapshot": _structured_memo_financial_snapshot(structured_memo),
        "conciseAnalysis": _structured_memo_concise_analysis(structured_memo),
        "presentationMode": str(
            structured_memo.get("presentation_mode") or structured_memo.get("presentationMode") or ""
        ),
    }


def _serialize_email_draft_month(draft) -> dict:
    structured_memo = _structured_memo_with_xero_metrics(draft)
    month_value = draft.month
    return {
        "draft_id": draft.id,
        "iso_month": month_value.isoformat(),
        "month": month_value.strftime("%B"),
        "year": month_value.year,
        "coverImage": structured_memo.get("cover_image"),
        "metrics": _extract_form_metrics(structured_memo),
        "metricSuggestions": _extract_metric_suggestions(structured_memo),
        "financialSnapshot": _structured_memo_financial_snapshot(structured_memo),
        "conciseAnalysis": _structured_memo_concise_analysis(structured_memo),
        "presentationMode": str(
            structured_memo.get("presentation_mode") or structured_memo.get("presentationMode") or ""
        ),
        **({"startupOverview": str(structured_memo.get("startupOverview") or "")}
           if "startupOverview" in structured_memo else {}),
        "highlights": _join_named_sections(structured_memo, _HIGHLIGHT_SECTIONS),
        "challenges": _join_text_items_with_newlines(structured_memo.get("lowlights")),
        "asks": _join_named_sections(structured_memo, [
            ("", "asks"),
        ]),
        "learnings": _structured_memo_section_text(structured_memo, "learnings"),
        "next30Days": _structured_memo_section_text(structured_memo, "next_30_days"),
    }


def _serialize_draft_results_bundle(drafts) -> Optional[dict]:
    if not drafts:
        return None

    current_month = _serialize_email_draft_month(drafts[0])
    past_months = [_serialize_email_draft_month(draft) for draft in reversed(drafts[1:])]

    editor_past_months = []
    for draft in drafts[1:3]:
        payload = _serialize_draft_for_editor(draft)
        editor_past_months.append(
            {
                "month": f"{payload['month']} {payload['year']}",
                **({"startupOverview": payload["startupOverview"]} if "startupOverview" in payload else {}),
                "highlights": payload["highlights"],
                "challenges": payload["challenges"],
                "asks": payload["asks"],
                "learnings": payload["learnings"],
                "next30Days": payload["next30Days"],
                "metrics": payload["metrics"],
                "metricSuggestions": payload["metricSuggestions"],
            }
        )

    return {
        "draft": {
            **_serialize_draft_for_editor(drafts[0]),
            "pastMonths": editor_past_months,
        },
        "current_month": current_month,
        "past_months": past_months,
        "months": [*past_months, current_month],
    }


def _get_run_or_404(run_id: str) -> ContentFactoryRun:
    return get_object_or_404(
        ContentFactoryRun,
        run_id=run_id,
        workflow=STARTUP_UPDATE_WORKFLOW,
    )


def _get_run_window_bounds(run: ContentFactoryRun) -> Tuple[Optional[datetime], Optional[datetime]]:
    period = run_activity_period(run.run_request or {})
    window = activity_window(period)
    if window:
        return window[0], window[1] - timedelta(microseconds=1)
    request_payload = run.run_request or {}
    start = parse_datetime(str(request_payload.get("backfill_window_start") or "").strip() or "")
    end = parse_datetime(str(request_payload.get("backfill_window_end") or "").strip() or "")
    return start, end


def _apply_run_window(queryset, run: ContentFactoryRun, field_name: str):
    start, end = _get_run_window_bounds(run)
    filters = {}
    if start is not None:
        filters[f"{field_name}__gte"] = start
    if end is not None:
        filters[f"{field_name}__lte"] = end
    if filters:
        queryset = queryset.filter(**filters)
    return queryset


def _get_run_max_source_threads(run: ContentFactoryRun) -> int:
    raw_value = (run.run_request or {}).get("max_source_threads", DEFAULT_MAX_SOURCE_THREADS)
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_SOURCE_THREADS
    return max(value, 1)


def _eligible_gmail_messages(run, organization, google_connection):
    """Eligible messages within this run's company, connection and activity window."""
    return _apply_run_window(
        GmailMessageArtifact.objects.filter(
            organization=organization,
            google_connection=google_connection,
            # The classifier contract requires context for every one of these
            # labels. Older hydration workers cleared the flag while rescoring.
            relevance_label__in=EXTRACTABLE_RELEVANCE_LABELS,
        ).exclude(gmail_thread_id=""),
        run,
        "internal_date",
    )


def _gmail_threads_to_hydrate(run, organization, google_connection, limit):
    hydrated = GmailThreadArtifact.objects.filter(
        organization=organization, google_connection=google_connection,
        gmail_thread_id=OuterRef("gmail_thread_id"),
        hydration_status=ArtifactProcessingStatus.HYDRATED,
    )
    messages = _eligible_gmail_messages(run, organization, google_connection)
    newest = [F("internal_date").desc(), F("pk").desc()]
    return messages.filter(~Exists(hydrated)).alias(
        position=Window(RowNumber(), partition_by=[F("gmail_thread_id")], order_by=newest),
    ).filter(position=1).order_by(*newest).values(
        "gmail_thread_id", "gmail_message_id", "internal_date",
    )[:limit]


def _gmail_threads_to_extract(run, organization, google_connection, limit):
    eligible = _eligible_gmail_messages(run, organization, google_connection)
    threads = GmailThreadArtifact.objects.filter(
        organization=organization, google_connection=google_connection,
        gmail_thread_id__in=eligible.order_by().values("gmail_thread_id"),
        hydration_status=ArtifactProcessingStatus.HYDRATED,
    ).order_by("gmail_thread_id")
    from startup_updates import receipt_rows
    if receipt_rows.enabled(run, "gmail"):
        return threads.filter(~Exists(receipt_rows.completed_gmail_threads(run)))[:limit]
    # Check the current run's receipts, including legacy ones, before fetching
    # message bodies. Never expand the entire mailbox into an SQL IN clause.
    receipts = (run.result or {}).get("source_evidence") or {}
    selected = []
    for thread_id in threads.values_list("gmail_thread_id", flat=True).iterator(chunk_size=256):
        if receipts.get(f"gmail:{thread_id}", {}).get("output") is None:
            selected.append(thread_id)
            if len(selected) == limit:
                break
    return threads.filter(gmail_thread_id__in=selected)


def _get_org_and_binding_for_run(run: ContentFactoryRun):
    organization_id = (run.run_request or {}).get("organization_id")
    organization = get_object_or_404(Organization, pk=organization_id) if organization_id else get_object_or_404(Organization, domain=normalize_domain(run.domain))
    binding_id = (run.run_request or {}).get("binding_id")
    binding = get_object_or_404(
        organization.user_startup_bindings.select_related("user", "google_connection"),
        id=binding_id,
    )
    from founder_tools.membership import has_membership, shared_workspace
    from startup_updates.revisions import RevisionConflict
    workspace = shared_workspace(organization)
    if workspace and not has_membership(binding.user, workspace):
        raise RevisionConflict("The selected account no longer has access to this startup.")
    for provider, pin in ((run.run_request or {}).get("source_connection_pins") or {}).items():
        if provider == "gmail":
            if pin and not GoogleConnection.objects.filter(pk=pin, user=binding.user).exists():
                raise RevisionConflict("The selected Gmail account changed.")
        elif pin and not ExternalServiceConnection.objects.filter(pk=pin, user=binding.user,
                organization=organization, provider=provider).exclude(status="disconnected").exists():
            raise RevisionConflict(f"The selected {provider} account changed. Recheck it before continuing.")
    google_connection_id = get_startup_update_run_google_connection_id(run)
    if "gmail" not in (run.run_request or {}).get("input_sources", ["gmail"]):
        google_connection = None
    elif google_connection_id is None:
        google_connection = google_connection_for_binding(binding)
        if google_connection is not None:
            if getattr(run, "authority_projection", False):
                run.refresh_from_db(fields=["run_request"])
            pin_startup_update_run_connection(run, google_connection.id)
    else:
        google_connection = get_object_or_404(GoogleConnection, id=google_connection_id)
    profile = getattr(organization, "startup_profile", None)
    if profile is None:
        _, profile = resolve_or_create_profile(domain=organization.domain)
    return organization, binding, google_connection, profile


def _gmail_connection_required_response() -> Response:
    return Response(
        {"error": "This run does not have a Gmail connection."},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _gmail_source_unavailable_payload(
    run: ContentFactoryRun,
    request,
    *,
    connection=None,
    warning: str = GMAIL_RECONNECT_WARNING,
) -> dict:
    from startup_updates import gmail_collection
    if connection and gmail_collection.enabled(run):
        gmail_collection.GmailCollection(run, connection).abandon_unread(warning)
    scope_status = gmail_scope_status_payload(connection)
    scope_status.update(
        {
            "hasGmailScope": False,
            "has_gmail_scope": False,
            "needsGmailReconnect": True,
            "needs_gmail_reconnect": True,
        }
    )
    return {
        "run": _serialize_run(run, request),
        "sourceUnavailable": True,
        "source_unavailable": True,
        "source": "gmail",
        "code": GMAIL_INSUFFICIENT_SCOPE_CODE,
        "retryable": False,
        "warning": warning,
        "mode": "backfill",
        "ingested_count": 0,
        "result_size_estimate": 0,
        "next_page_token": None,
        "history_id": "",
        "cursor_reset": False,
        "reused_existing_count": 0,
        "relevance_counts": {
            GmailRelevanceLabel.RELEVANT: 0,
            GmailRelevanceLabel.UPDATE_WORTHY: 0,
            GmailRelevanceLabel.BACKGROUND: 0,
            GmailRelevanceLabel.IRRELEVANT: 0,
            GmailRelevanceLabel.AMBIGUOUS: 0,
            GmailRelevanceLabel.PENDING: 0,
        },
        "message_ids": [],
        **scope_status,
    }


def _gmail_source_unavailable_response(run: ContentFactoryRun, request, *, connection=None) -> Response:
    return Response(
        _gmail_source_unavailable_payload(run, request, connection=connection),
        status=status.HTTP_200_OK,
    )


def _update_run_step(run: ContentFactoryRun, *, step_key: str):
    if run.status == ContentFactoryRunStatus.CANCELLED:
        return
    if run.status == ContentFactoryRunStatus.QUEUED:
        run.status = ContentFactoryRunStatus.RUNNING
    run.current_step = step_key
    run.save(update_fields=["status", "current_step", "updated_at"])


def _slack_authority_error_response(exc: Exception) -> Response:
    return Response(
        {"error": str(exc)},
        status=status.HTTP_409_CONFLICT,
    )


def _slack_authority_guarded(callback):
    """Map a mixed-source run's revoked Slack authority to a stable 409."""

    @wraps(callback)
    def wrapped(*args, **kwargs):
        try:
            return callback(*args, **kwargs)
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)

    return wrapped


class StartupProfileView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        serializer = StartupProfileUpsertSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        user = get_object_or_404(User, pk=data["user_id"])
        organization, profile = resolve_or_create_profile(domain=data["domain"])
        profile = seed_startup_profile(profile)

        update_fields = []
        for field_name in [
            "company_aliases",
            "domain_aliases",
            "product_names",
            "founder_names",
            "team_names",
            "investor_names",
            "investor_domains",
            "competitor_names",
            "competitor_domains",
            "customer_names",
            "customer_domains",
            "prospect_names",
            "prospect_domains",
            "positive_keywords",
            "negative_keywords",
            "kpi_definitions",
            "default_currency",
            "stage",
            "organization_kind",
            "notes",
        ]:
            if field_name in data and getattr(profile, field_name) != data[field_name]:
                setattr(profile, field_name, data[field_name])
                update_fields.append(field_name)

        if update_fields:
            update_fields.append("updated_at")
            profile.save(update_fields=update_fields)

        binding = bind_user_to_startup(
            user=user,
            organization=organization,
            google_connection=google_connection_for_org(user, organization, adopt_unassigned=True),
            role=data.get("role", ""),
            is_default_for_gmail=bool(data.get("is_default_for_gmail", True)),
        )

        return Response(
            {
                "profile": _serialize_profile(profile),
                "binding": _serialize_binding(binding),
                "google_connected": bool(binding.google_connection),
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateRunView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    def post(self, request):
        serializer = StartupUpdateRunCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        user = get_object_or_404(User, pk=data["user_id"])
        binding = get_default_binding_for_domain(user=user, domain=data["domain"])
        if binding is None:
            return Response(
                {"error": "No startup binding found for this user and domain."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        explicit_sources = data.get("input_sources") or data.get("inputSources") or []
        if data.get("use_connected_sources") and not explicit_sources:
            from startup_updates.preflight import connected_update_sources
            explicit_sources = connected_update_sources(binding.user, binding.organization)
            if not explicit_sources:
                return Response({"error": "no_connected_sources",
                    "detail": "Connect a tool to MLAI before Pulse can draft this update."},
                    status=status.HTTP_400_BAD_REQUEST)
        input_sources = normalize_startup_update_input_sources(explicit_sources)
        raw_target_month = data.get("target_month") or data.get("targetMonth")
        try:
            # A service run without a month keeps the current month. Older
            # Valley workers send no month and only skip a company that already
            # has a draft for the current UTC month, so a previous-month default
            # here would start a new scheduled run on every ops pass during
            # days 1-7. Current workers always send an explicit month.
            target_month = parse_startup_update_target_month(raw_target_month or None)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        google_connection = google_connection_for_binding(binding)
        # Preserve the complete selection. The durable preflight reports every
        # failed permission/read together; admission must not silently remove
        # Gmail or stop after inspecting only that source.
        gmail_scope_warnings = {}
        if "gmail" in input_sources and google_connection is not None and binding.google_connection_id != google_connection.id:
            binding.google_connection = google_connection
            binding.save(update_fields=["google_connection", "updated_at"])

        organization = binding.organization
        _, profile = resolve_or_create_profile(domain=organization.domain)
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
            active_target_month = get_startup_update_run_target_month(conflicting_run)
            return Response(
                {
                    "run": _serialize_run(conflicting_run, request),
                    "run_id": conflicting_run.run_id,
                    "status": conflicting_run.status,
                    "current_step": conflicting_run.current_step,
                    "reused_existing_run": True,
                    "target_month_conflict": True,
                    "requested_target_month": target_month.isoformat(),
                    "active_target_month": active_target_month.isoformat() if active_target_month else None,
                    "error": "Another monthly update generation is already active for this startup.",
                    "profile": _serialize_profile(profile),
                    "binding": _serialize_binding(binding),
                },
                status=status.HTTP_200_OK,
            )
        dispatch_required = existing_run is None or _should_dispatch_existing_run(existing_run)
        run = create_startup_update_run(
            organization=organization,
            binding=binding,
            window_months=data.get("window_months", DEFAULT_BACKFILL_MONTHS),
            input_sources=input_sources,
            source_warnings=gmail_scope_warnings,
            target_month=target_month,
        )
        if google_connection is not None and gmail_required_for_sources(input_sources):
            GmailSyncCursor.objects.get_or_create(
                organization=organization,
                google_connection=google_connection,
            )

        payload = {
            "run": _serialize_run(run, request),
            "run_id": run.run_id,
            "status": run.status,
            "current_step": run.current_step,
            "reused_existing_run": existing_run is not None,
            "profile": _serialize_profile(profile),
            "binding": _serialize_binding(binding),
        }
        if dispatch_required:
            dispatch_result = _dispatch_run_to_valley(run)
            if not dispatch_result:
                payload.update(_valley_dispatch_failure_payload(run, dispatch_result))
                return Response(payload, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response(payload, status=status.HTTP_200_OK if existing_run else status.HTTP_201_CREATED)


class StartupUpdateActiveRunView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        domain = normalize_domain(request.query_params.get("domain") or "")
        binding_id = _parse_optional_int(request.query_params.get("binding_id"))
        google_connection_id = _parse_optional_int(request.query_params.get("google_connection_id"))
        input_sources = _input_sources_from_query_params(request.query_params)

        if not domain or binding_id is None:
            return Response(
                {"error": "domain and binding_id query parameters are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization = get_object_or_404(Organization, domain=domain)
        binding = get_object_or_404(
            organization.user_startup_bindings.select_related("user", "google_connection"),
            id=binding_id,
        )
        if google_connection_id is None:
            google_connection_id = binding.google_connection_id or getattr(binding.user, "google_connection_id", None)

        run = get_open_startup_update_run(
            organization=organization,
            google_connection_id=google_connection_id,
            input_sources=input_sources,
        )
        if run is None:
            return Response(None, status=status.HTTP_200_OK)

        return Response(_serialize_run_progress(run), status=status.HTTP_200_OK)


class StartupUpdateRunStatusView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request, run_id: str):
        run = _get_run_or_404(run_id)
        return Response(_serialize_run_progress(run), status=status.HTTP_200_OK)


class StartupUpdateIngestNextPageView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = StartupUpdateIngestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        if google_connection is None:
            return _gmail_connection_required_response()
        if not has_gmail_read_scope(google_connection):
            return _gmail_source_unavailable_response(run, request, connection=google_connection)
        _update_run_step(run, step_key="gmail_backfill")
        cursor, _ = GmailSyncCursor.objects.get_or_create(
            organization=organization,
            google_connection=google_connection,
        )

        mode = data.get("mode", "backfill")

        run_request = run.run_request or {}
        start_raw = run_request.get("backfill_window_start")
        end_raw = run_request.get("backfill_window_end")
        if start_raw and end_raw:
            after_dt = datetime.fromisoformat(start_raw)
            before_dt = datetime.fromisoformat(end_raw)
            if timezone.is_naive(after_dt):
                after_dt = timezone.make_aware(after_dt, timezone=dt_timezone.utc)
            if timezone.is_naive(before_dt):
                before_dt = timezone.make_aware(before_dt, timezone=dt_timezone.utc)
        else:
            after_dt, before_dt = default_backfill_window(
                window_months=int(run_request.get("window_months") or DEFAULT_BACKFILL_MONTHS)
            )

        sync_result = None
        try:
            if mode == "incremental":
                start_history_id = data.get("start_history_id") or cursor.last_history_id
                if start_history_id:
                    try:
                        sync_result = sync_history_metadata_page(
                            organization=organization,
                            connection=google_connection,
                            profile=profile,
                            start_history_id=start_history_id,
                            page_token=data.get("page_token"),
                            max_results=data.get("max_results", 250),
                        )
                    except StaleHistoryCursorError:
                        cursor.last_history_id = ""
                        cursor.backfill_completed_at = None
                        cursor.save(update_fields=["last_history_id", "backfill_completed_at", "updated_at"])
                        after_dt, before_dt = default_backfill_window(
                            window_months=int(run_request.get("window_months") or DEFAULT_BACKFILL_MONTHS)
                        )
                        sync_result = sync_message_metadata_page(
                            organization=organization,
                            connection=google_connection,
                            profile=profile,
                            after_dt=after_dt,
                            before_dt=before_dt,
                            page_token=data.get("page_token"),
                            max_results=data.get("max_results", 250),
                        )
                        sync_result["cursor_reset"] = True
                else:
                    after_dt, before_dt = default_backfill_window(
                        window_months=int(run_request.get("window_months") or DEFAULT_BACKFILL_MONTHS)
                    )
                    sync_result = sync_message_metadata_page(
                        organization=organization,
                        connection=google_connection,
                        profile=profile,
                        after_dt=after_dt,
                        before_dt=before_dt,
                        page_token=data.get("page_token"),
                        max_results=data.get("max_results", 250),
                    )
                    sync_result["mode"] = "backfill"
            else:
                sync_result = sync_message_metadata_page(
                    organization=organization,
                    connection=google_connection,
                    profile=profile,
                    after_dt=after_dt,
                    before_dt=before_dt,
                    page_token=data.get("page_token"),
                    max_results=data.get("max_results", 250),
                )
        except Exception as exc:
            if is_gmail_insufficient_permissions_error(exc):
                return _gmail_source_unavailable_response(run, request, connection=google_connection)
            raise

        cursor.backfill_window_start = after_dt
        cursor.backfill_window_end = before_dt
        if sync_result["artifacts"]:
            cursor.last_message_internal_date = max(item.internal_date for item in sync_result["artifacts"])
            cursor.last_synced_internal_date = timezone.now()
            artifact_history_ids = [int(item.history_id) for item in sync_result["artifacts"] if str(item.history_id or "").isdigit()]
            if artifact_history_ids:
                cursor.last_history_id = str(max(artifact_history_ids))
        if sync_result.get("history_id"):
            cursor.last_history_id = sync_result["history_id"]
        if not sync_result.get("next_page_token") and sync_result.get("page_complete", True):
            cursor.backfill_completed_at = timezone.now()
        cursor.save()

        counts = {
            GmailRelevanceLabel.RELEVANT: 0,
            GmailRelevanceLabel.UPDATE_WORTHY: 0,
            GmailRelevanceLabel.BACKGROUND: 0,
            GmailRelevanceLabel.IRRELEVANT: 0,
            GmailRelevanceLabel.AMBIGUOUS: 0,
            GmailRelevanceLabel.PENDING: 0,
        }
        for artifact in sync_result["artifacts"]:
            counts[artifact.relevance_label] = counts.get(artifact.relevance_label, 0) + 1

        return Response(
            {
                "run": _serialize_run(run, request),
                "mode": sync_result.get("mode", mode),
                "ingested_count": len(sync_result["artifacts"]),
                "result_size_estimate": sync_result["result_size_estimate"],
                "next_page_token": sync_result["next_page_token"],
                "page_complete": sync_result.get("page_complete", True),
                "history_id": sync_result.get("history_id", ""),
                "cursor_reset": bool(sync_result.get("cursor_reset", False)),
                "reused_existing_count": int(sync_result.get("reused_existing_count") or 0),
                "relevance_counts": counts,
                "message_ids": [artifact.gmail_message_id for artifact in sync_result["artifacts"]],
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateHydrateThreadsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = StartupUpdateThreadHydrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        if google_connection is None:
            return _gmail_connection_required_response()
        if not has_gmail_read_scope(google_connection):
            payload = _gmail_source_unavailable_payload(run, request, connection=google_connection)
            payload.update({"hydrated_thread_ids": [], "hydrated_count": 0, "attachment_count": 0})
            return Response(payload, status=status.HTTP_200_OK)
        _update_run_step(run, step_key="thread_hydration")

        thread_ids = set(data.get("thread_ids") or [])
        if data.get("message_ids"):
            for artifact in GmailMessageArtifact.objects.filter(
                organization=organization,
                google_connection=google_connection,
                gmail_message_id__in=data["message_ids"],
            ):
                thread_ids.add(artifact.gmail_thread_id)

        if not thread_ids:
            return Response(
                {"error": "At least one thread_id or message_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        hydrated = []
        attachment_count = 0
        fetch_attachments = bool(data.get("fetch_attachments", False))
        from startup_updates import gmail_collection
        collector = gmail_collection.GmailCollection(run, google_connection) if gmail_collection.enabled(run) else None
        try:
            for thread_id in sorted(thread_ids):
                if collector:
                    if collector.rows_for(gmail_collection.PLAN).filter(source_id=thread_id, extraction_version="ready").exists():
                        hydrated.append(thread_id)
                        continue
                    if collector.hydrate(thread_id, fetch_attachments=fetch_attachments):
                        hydrated.append(thread_id)
                    attachment_count += collector.attachments_hydrated
                    # Each worker turn reads at most one full provider message.
                    break
                thread_artifact = hydrate_thread_artifact(
                    organization=organization,
                    connection=google_connection,
                    thread_id=thread_id,
                    profile=profile,
                    fetch_attachments=fetch_attachments,
                )
                attachment_count += len(thread_artifact.attachment_ids or [])
                hydrated.append(thread_artifact.gmail_thread_id)
        except Exception as exc:
            if is_gmail_insufficient_permissions_error(exc):
                payload = _gmail_source_unavailable_payload(run, request, connection=google_connection)
                payload.update({"hydrated_thread_ids": hydrated, "hydrated_count": len(hydrated), "attachment_count": attachment_count})
                return Response(payload, status=status.HTTP_200_OK)
            raise

        return Response(
            {
                "run": _serialize_run(run, request),
                "hydrated_thread_ids": hydrated,
                "hydrated_count": len(hydrated),
                "attachment_count": attachment_count,
                **({"has_more": len(hydrated) < len(thread_ids)} if collector else {}),
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateHydrationCandidatesView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        if google_connection is None:
            return _gmail_connection_required_response()
        _update_run_step(run, step_key="thread_hydration")
        from startup_updates import gmail_collection
        rows = (gmail_collection.GmailCollection(run, google_connection).candidates(limit) if gmail_collection.enabled(run)
                else _gmail_threads_to_hydrate(run, organization, google_connection, limit))
        candidates = [
            {
                "gmail_thread_id": item["gmail_thread_id"],
                "source_message_ids": [item["gmail_message_id"]],
                "latest_message_internal_date": item["internal_date"].isoformat(),
            }
            for item in rows
        ]

        return Response(
            {
                "run": _serialize_run(run, request),
                "count": len(candidates),
                "threads": candidates,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateClassificationBatchView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        if google_connection is None:
            return _gmail_connection_required_response()
        _update_run_step(run, step_key="relevance_classification")

        from startup_updates.source_evidence import classification_version
        classifier_version = classification_version(run)
        queryset = _apply_run_window(
            GmailMessageArtifact.objects.filter(
                organization=organization,
                google_connection=google_connection,
            ).filter(Q(header_values__reporting_classifier_version__isnull=True) | ~Q(header_values__reporting_classifier_version=classifier_version)).order_by("-heuristic_score", "-internal_date"),
            run,
            "internal_date",
        )[:limit]

        from startup_updates import gmail_collection
        versioned = gmail_collection.enabled(run)
        if versioned:
            queryset = queryset.defer("cleaned_text").annotate(
                classification_excerpt=Substr("cleaned_text", 1, gmail_collection.CLASSIFIER_CHARS),
                full_text_size=Length("cleaned_text"),
            )
        payload = []
        for artifact in queryset:
            payload.append(
                {
                    "gmail_message_id": artifact.gmail_message_id,
                    "gmail_thread_id": artifact.gmail_thread_id,
                    "internal_date": artifact.internal_date.isoformat(),
                    "subject": artifact.subject,
                    "from_address": artifact.from_address,
                    "to_addresses": artifact.to_addresses or [],
                    "cc_addresses": artifact.cc_addresses or [],
                    "snippet": artifact.snippet,
                    "cleaned_text": artifact.classification_excerpt if versioned else artifact.cleaned_text,
                    "attachment_manifest": artifact.attachment_manifest or [],
                    "heuristic_score": artifact.heuristic_score,
                    "heuristic_reasons": [*(artifact.heuristic_reasons or []), "full_message_requires_extraction"]
                        if versioned and artifact.full_text_size > gmail_collection.CLASSIFIER_CHARS else artifact.heuristic_reasons or [],
                }
            )

        return Response(
            {
                "run": _serialize_run(run, request),
                "count": len(payload),
                "messages": payload,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateClassificationResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = ClassificationResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        if google_connection is None:
            return _gmail_connection_required_response()
        _update_run_step(run, step_key="relevance_classification")

        from startup_updates import gmail_collection
        versioned = gmail_collection.enabled(run)
        messages = GmailMessageArtifact.objects.only("id", "header_values")
        if versioned:
            messages = messages.annotate(full_text_size=Length("cleaned_text"))
        updated = 0
        for item in serializer.validated_data["results"]:
            artifact = get_object_or_404(
                messages,
                organization=organization,
                google_connection=google_connection,
                gmail_message_id=item["gmail_message_id"],
            )
            if versioned and artifact.full_text_size > gmail_collection.CLASSIFIER_CHARS and item["relevance_label"] not in EXTRACTABLE_RELEVANCE_LABELS:
                item = {**item, "relevance_label": GmailRelevanceLabel.AMBIGUOUS, "needs_thread_context": True,
                        "relevance_reason": "The classifier saw an excerpt. Extract the complete Gmail message before deciding."}
            artifact.relevance_label = item["relevance_label"]
            artifact.relevance_score = item.get("relevance_score", 0.0)
            artifact.relevance_reason = item.get("relevance_reason", "")
            artifact.needs_thread_context = classified_needs_thread_context(item)
            from startup_updates.source_evidence import classification_version
            artifact.header_values = {**(artifact.header_values or {}), "reporting_classifier_version": classification_version(run)}
            artifact.classified_at = timezone.now()
            artifact.save(
                update_fields=[
                    "relevance_label",
                    "relevance_score",
                    "relevance_reason",
                    "needs_thread_context",
                    "classified_at",
                    "header_values",
                    "updated_at",
                ]
            )
            updated += 1

        return Response(
            {
                "run": _serialize_run(run, request),
                "updated_count": updated,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateExtractionBatchView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        if google_connection is None:
            return _gmail_connection_required_response()
        if not has_gmail_read_scope(google_connection):
            payload = _gmail_source_unavailable_payload(run, request, connection=google_connection)
            payload.update({"count": 0, "threads": []})
            return Response(payload, status=status.HTTP_200_OK)
        _update_run_step(run, step_key="event_extraction")
        from startup_updates import gmail_collection
        if gmail_collection.enabled(run):
            try:
                pieces = gmail_collection.GmailCollection(run, google_connection).batch()
            except Exception as exc:
                if not is_gmail_insufficient_permissions_error(exc):
                    raise
                payload = _gmail_source_unavailable_payload(run, request, connection=google_connection)
                return Response({**payload, "count": 0, "threads": []})
            return Response({"run": _serialize_run(run, request), "count": len(pieces), "threads": pieces})
        from startup_updates.source_evidence import period_gmail_bundle, stage_source
        queryset = _gmail_threads_to_extract(run, organization, google_connection, limit)
        bundles = []
        start, end = _get_run_window_bounds(run)
        try:
            for thread_artifact in queryset.iterator(chunk_size=1):
                attachments = ensure_thread_attachments_hydrated(
                    organization=organization, connection=google_connection, thread_artifact=thread_artifact,
                )
                eligible_messages = _apply_run_window(GmailMessageArtifact.objects.filter(
                    organization=organization, google_connection=google_connection,
                    gmail_thread_id=thread_artifact.gmail_thread_id), run, "internal_date")
                message_ids = set(eligible_messages.values_list("gmail_message_id", flat=True))
                eligible_attachments = [item for item in attachments if item.message_artifact.gmail_message_id in message_ids]
                bundle = period_gmail_bundle(thread_artifact, start=start, end=end,
                    attachments=[_serialize_attachment(item) for item in eligible_attachments])
                staged = stage_source(run, "gmail", thread_artifact.gmail_thread_id, bundle)
                if staged is not None:
                    bundles.append(staged)
            if bundles:
                run.save(update_fields=["result", "updated_at"])

        except Exception as exc:
            if is_gmail_insufficient_permissions_error(exc):
                payload = _gmail_source_unavailable_payload(run, request, connection=google_connection)
                payload.update({"count": 0, "threads": []})
                return Response(payload, status=status.HTTP_200_OK)
            raise

        return Response(
            {
                "run": _serialize_run(run, request),
                "count": len(bundles),
                "threads": bundles,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateExtractionResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = ExtractionResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        if google_connection is None:
            return _gmail_connection_required_response()
        _update_run_step(run, step_key="event_extraction")

        backups = get_startup_update_run_cancel_backups(run)
        backups_changed = False
        event_count = 0
        metric_count = 0
        attachment_count = 0
        from startup_updates.source_evidence import complete_source
        from startup_updates import gmail_collection
        collector = gmail_collection.GmailCollection(run, google_connection) if gmail_collection.enabled(run) else None
        for item in serializer.validated_data["results"]:
            if collector:
                completed_thread = collector.submit(item)
            else:
                complete_source(run, "gmail", item["gmail_thread_id"], item)
                completed_thread = True
            thread_artifact = get_object_or_404(
                GmailThreadArtifact.objects.only("id", "gmail_thread_id"),
                organization=organization,
                google_connection=google_connection,
                gmail_thread_id=item["gmail_thread_id"],
            )
            if completed_thread:
                thread_artifact.extraction_status = item.get(
                    "extraction_status",
                    ArtifactProcessingStatus.PROCESSED,
                )
                thread_artifact.extracted_at = timezone.now()
                thread_artifact.save(update_fields=["extraction_status", "extracted_at", "updated_at"])

            for attachment_update in item.get("attachment_updates", []):
                attachment = get_object_or_404(
                    GmailAttachmentArtifact,
                    organization=organization,
                    id=attachment_update["id"],
                )
                attachment.extracted_text = attachment_update.get("extracted_text", "")
                attachment.extraction_status = attachment_update.get(
                    "extraction_status",
                    ArtifactProcessingStatus.PROCESSED,
                )
                attachment.parse_notes = attachment_update.get("parse_notes", "")
                attachment.extracted_at = timezone.now()
                attachment.save(
                    update_fields=[
                        "extracted_text",
                        "extraction_status",
                        "parse_notes",
                        "extracted_at",
                        "updated_at",
                    ]
                )
                attachment_count += 1

            for event_data in item.get("events", []):
                existing_event = StartupEvent.objects.filter(
                    organization=organization,
                    canonical_key=event_data["canonical_key"],
                ).first()
                if existing_event is not None:
                    backups_changed = _backup_event_if_needed(run, existing_event, backups) or backups_changed
                StartupEvent.objects.update_or_create(
                    organization=organization,
                    canonical_key=event_data["canonical_key"],
                    defaults={
                        "run": run,
                        "event_type": event_data["event_type"],
                        "title": event_data["title"],
                        "summary": event_data.get("summary", ""),
                        "event_date": event_data.get("event_date"),
                        "month_bucket": event_data["month_bucket"],
                        "date_precision": event_data.get("date_precision"),
                        "sentiment": event_data.get("sentiment", ""),
                        "investor_importance": event_data.get("investor_importance", 3),
                        "quantitative_facts": event_data.get("quantitative_facts", []),
                        "evidence_message_ids": event_data.get("evidence_message_ids", []),
                        "evidence_attachment_ids": event_data.get("evidence_attachment_ids", []),
                        "source_thread_ids": event_data.get("source_thread_ids", []),
                        "confidence": event_data.get("confidence", 0.0),
                        "status": event_data.get("status", "open"),
                        "needs_review": bool(event_data.get("needs_review", False)),
                        "merge_notes": event_data.get("merge_notes", ""),
                    },
                )
                event_count += 1

            for metric_data in item.get("metrics", []):
                existing_metric = StartupMetricObservation.objects.filter(
                    organization=organization,
                    source_thread=thread_artifact,
                    metric_key=metric_data["metric_key"],
                    period_month=metric_data["period_month"],
                    value_text=metric_data["value_text"],
                ).first()
                if existing_metric is not None:
                    backups_changed = _backup_metric_if_needed(run, existing_metric, backups) or backups_changed
                StartupMetricObservation.objects.update_or_create(
                    organization=organization,
                    source_thread=thread_artifact,
                    metric_key=metric_data["metric_key"],
                    period_month=metric_data["period_month"],
                    value_text=metric_data["value_text"],
                    defaults={
                        "run": run,
                        "metric_name": metric_data["metric_name"],
                        "value_number": metric_data.get("value_number"),
                        "unit": metric_data.get("unit", ""),
                        "observed_at": metric_data.get("observed_at"),
                        "confidence": metric_data.get("confidence", 0.0),
                        "evidence_message_ids": metric_data.get("evidence_message_ids", []),
                        "evidence_attachment_ids": metric_data.get("evidence_attachment_ids", []),
                        "source_provider": "gmail",
                        "source_record_ids": [],
                        "source_metadata": {"source": "gmail_thread_extraction", "source_fingerprint": item.get("source_fingerprint"), "quality": "model_extracted"},
                        "summary": metric_data.get("summary", ""),
                    },
                )
                metric_count += 1

        if backups_changed:
            set_startup_update_run_cancel_backups(run, backups)
        run.save(update_fields=["result", "updated_at"])

        return Response(
            {
                "run": _serialize_run(run, request),
                "event_count": event_count,
                "metric_count": metric_count,
                "attachment_count": attachment_count,
            },
            status=status.HTTP_200_OK,
        )


def _slack_thread_public_id(
    thread: SlackThreadArtifact,
    authority: SlackRunAuthority,
) -> str:
    return authority.thread_public_id(thread.channel_id, thread.thread_ts)


def _run_slack_channel_ids(run: ContentFactoryRun) -> list[str]:
    raw_channel_ids = (run.run_request or {}).get("slack_channel_ids") or []
    if not isinstance(raw_channel_ids, (list, tuple)):
        return []
    return [str(item or "").strip() for item in raw_channel_ids if str(item or "").strip()]


def _active_slack_connection_for_run(
    *,
    binding: UserStartupBinding,
    organization: Organization,
) -> Optional[ExternalServiceConnection]:
    return latest_external_connection_for_startup(user=binding.user,
        organization=organization, provider=ExternalServiceProvider.SLACK)


def _resolve_run_slack_connection(
    *,
    run: ContentFactoryRun,
    binding: UserStartupBinding,
    organization: Organization,
) -> tuple[ExternalServiceConnection, Optional[SlackRunAuthority]]:
    expected = slack_run_authority_from_request(run.run_request)
    if expected is None and slack_run_authority_is_present(run.run_request):
        raise ConnectorOAuthError(
            "This startup-update run has an invalid Slack authority. Start a new run."
        )
    if expected is not None:
        if (
            expected.user_id != binding.user_id
            or expected.organization_id != organization.pk
        ):
            raise ConnectorOAuthError(
                "This startup-update run is pinned to a different Slack authority."
            )
        connection = (
            ExternalServiceConnection.objects.filter(
                pk=expected.connection_id,
                user_id=expected.user_id,
                organization_id=expected.organization_id,
                provider=ExternalServiceProvider.SLACK,
            )
            .first()
        )
        if connection is None:
            raise ConnectorOAuthError(
                "The Slack authority for this startup-update run is no longer available."
            )
    else:
        connection = _active_slack_connection_for_run(
            binding=binding,
            organization=organization,
        )
        if connection is None:
            raise ConnectorOAuthError("Slack is not connected.")
    return connection, expected


def _locked_slack_run_context(
    run_id: str,
    *, request=None, load=None, initial_run=None, capture_job=False,
) -> tuple[
    ContentFactoryRun,
    Organization,
    UserStartupBinding,
    Any,
    ExternalServiceConnection,
    SlackRunAuthority,
]:
    # Resolve immutable ids without locks, then follow the connector-wide
    # canonical order user -> grants -> connection -> run. Disconnect uses the
    # same order before erasing run lineage, avoiding a run/user deadlock.
    load = load or get_object_or_404
    initial_run = initial_run or load(
        ContentFactoryRun,
        run_id=run_id,
        workflow=STARTUP_UPDATE_WORKFLOW,
    )
    from startup_updates.execution import validate_execution
    token = request.headers.get("X-Pulse-Execution-Token") if request else None
    if not capture_job:
        validate_execution(initial_run, token)
    if (initial_run.run_request or {}).get("source_preflight_version") and not (initial_run.run_request or {}).get("source_preflight_complete"):
        from startup_updates.revisions import RevisionConflict
        raise RevisionConflict("Check every selected source before collecting or saving evidence.")
    organization = get_object_or_404(
        Organization,
        domain=normalize_domain(initial_run.domain),
    )
    binding = get_object_or_404(
        organization.user_startup_bindings.select_related("user"),
        id=(initial_run.run_request or {}).get("binding_id"),
    )
    connection, initial_expected = _resolve_run_slack_connection(
        run=initial_run,
        binding=binding,
        organization=organization,
    )
    locked_connection = _lock_slack_connection_authority(
        _slack_connection_authority(connection)
    )
    authority = slack_run_authority_for_connection(locked_connection)
    if initial_expected is not None and authority != initial_expected:
        raise ConnectorOAuthError(
            "Slack authorization changed after this startup-update run began. Start a new run."
        )

    run = load(
        ContentFactoryRun.objects.select_for_update(),
        pk=initial_run.pk,
        run_id=run_id,
        workflow=STARTUP_UPDATE_WORKFLOW,
        domain=initial_run.domain,
    )
    if not capture_job:
        validate_execution(run, token)
    locked_binding_id = (run.run_request or {}).get("binding_id")
    if str(locked_binding_id or "") != str(binding.pk):
        raise ConnectorOAuthError(
            "The startup-update binding changed while Slack authority was being locked."
        )
    locked_expected = slack_run_authority_from_request(run.run_request)
    if locked_expected is None and slack_run_authority_is_present(run.run_request):
        raise ConnectorOAuthError(
            "This startup-update run has an invalid Slack authority. Start a new run."
        )
    if locked_expected is not None and locked_expected != authority:
        raise ConnectorOAuthError(
            "Slack authorization changed after this startup-update run began. Start a new run."
        )
    if locked_expected is None:
        if getattr(run, "authority_projection", False):
            run.refresh_from_db(fields=["run_request"])
        run.run_request = pin_slack_run_authority(run.run_request, authority)
        # A legacy run may have captured organization-wide selections. Replace
        # them while the exact connection is locked so another Slack identity's
        # channel ids can never be carried into this run.
        run.run_request["slack_channel_ids"] = list(
            slack_source_queryset(SlackChannelSelection).filter(
                connection=locked_connection,
                selected=True,
            ).values_list("channel_id", flat=True)
        )
        run.save(update_fields=["run_request", "updated_at"])

    organization, locked_binding, _google_connection, profile = (
        _get_org_and_binding_for_run(run)
    )
    if locked_binding.pk != binding.pk:
        raise ConnectorOAuthError(
            "The startup-update binding changed while Slack authority was being locked."
        )
    return run, organization, locked_binding, profile, locked_connection, authority


def _locked_pipeline_run_context(
    run_id: str, *, request=None, load=None, capture_job=False,
) -> tuple[ContentFactoryRun, Organization, UserStartupBinding, Any, Any]:
    """Lock a downstream run at its source-authority linearization point."""

    initial_run = load(ContentFactoryRun, run_id=run_id, workflow=STARTUP_UPDATE_WORKFLOW) if load else _get_run_or_404(run_id)
    load = load or get_object_or_404
    from startup_updates.execution import validate_execution
    if not capture_job:
        validate_execution(initial_run, request.headers.get("X-Pulse-Execution-Token") if request else None)
    if (initial_run.run_request or {}).get("source_preflight_version") and not (initial_run.run_request or {}).get("source_preflight_complete"):
        from startup_updates.revisions import RevisionConflict
        raise RevisionConflict("Check every selected source before collecting or saving evidence.")
    request_payload = initial_run.run_request or {}
    input_sources = request_payload.get("input_sources") or []
    if (
        ExternalServiceProvider.SLACK in input_sources
        or slack_run_authority_is_present(request_payload)
    ):
        (
            run,
            organization,
            binding,
            profile,
            _connection,
            _authority,
        ) = _locked_slack_run_context(run_id, request=request, load=load, initial_run=initial_run, capture_job=capture_job)
        _organization, _binding, google_connection, _profile = (
            _get_org_and_binding_for_run(run)
        )
        if not capture_job:
            validate_execution(run, request.headers.get("X-Pulse-Execution-Token") if request else None)
        return run, organization, binding, google_connection, profile

    run = load(
        ContentFactoryRun.objects.select_for_update(),
        pk=initial_run.pk,
        run_id=run_id,
        workflow=STARTUP_UPDATE_WORKFLOW,
    )
    if not capture_job:
        validate_execution(run, request.headers.get("X-Pulse-Execution-Token") if request else None)
    return (run, *_get_org_and_binding_for_run(run))


class StartupUpdateSlackBackfillView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request, run_id: str):
        try:
            with transaction.atomic():
                (
                    run,
                    _organization,
                    _binding,
                    _profile,
                    connection,
                    authority,
                ) = _locked_slack_run_context(run_id, request=request)
                cancelled_response = _reject_if_run_cancelled(run)
                if cancelled_response is not None:
                    return cancelled_response
                _update_run_step(run, step_key="slack_backfill")
                channel_ids = _run_slack_channel_ids(run)
                if not channel_ids and "automatic_source_scope" not in (run.run_request or {}):
                    channel_ids = list(
                        slack_source_queryset(SlackChannelSelection).filter(
                            connection=connection,
                            selected=True,
                        ).values_list("channel_id", flat=True)
                    )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        try:
            oldest, latest = _get_run_window_bounds(run)
            sync_result = sync_slack_connection_page(
                connection,
                run_id=run.run_id,
                channel_ids=channel_ids,
                oldest=oldest,
                latest=latest,
                include_unselected="automatic_source_scope" in (run.run_request or {}),
            )
        except ConnectorRateLimitError as exc:
            sync_result = {
                "connectionId": connection.id,
                "connection_id": connection.id,
                "provider": "slack",
                "status": "rate_limited",
                "messagesSynced": 0,
                "messages_synced": 0,
                "threadsTouched": 0,
                "threads_touched": 0,
                "channels": [],
                "has_more": True,
                "retry_after_seconds": exc.retry_after_seconds,
            }
        except ConnectorConfigurationError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except ConnectorOAuthError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except requests.RequestException as exc:
            return Response(
                {
                    "error": "Slack backfill timed out or failed while contacting Slack.",
                    "detail": str(exc),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        try:
            with transaction.atomic():
                (
                    run,
                    _organization,
                    _binding,
                    _profile,
                    locked_connection,
                    locked_authority,
                ) = _locked_slack_run_context(run_id, request=request)
                if (
                    locked_connection.pk != connection.pk
                    or locked_authority != authority
                ):
                    raise ConnectorOAuthError(
                        "Slack authorization changed while backfill was in progress."
                    )
                run_request = dict(run.run_request or {})
                run_request["slack_channel_ids"] = channel_ids
                if run_request.get("narrative_period") and not sync_result.get("has_more"):
                    from startup_updates.activity_scope import prepare_activity_classification
                    artifacts = slack_source_queryset(SlackThreadArtifact).filter(connection=locked_connection, channel_id__in=channel_ids)
                    artifacts = _slack_threads_in_run_window(artifacts, run, locked_connection)
                    run_request = prepare_activity_classification(run_request, "slack", artifacts)
                external_context = dict(run_request.get("external_context") or {})
                slack_context = dict(external_context.get("slack") or {})
                slack_context["selected_channel_ids"] = channel_ids
                slack_context["last_sync"] = sync_result
                external_context["slack"] = slack_context
                run_request["external_context"] = external_context
                run.run_request = run_request
                run.save(update_fields=["run_request", "updated_at"])
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)

        return Response(
            {
                "run": _serialize_run(run, request),
                **sync_result,
                "has_more": bool(sync_result.get("has_more")),
            },
            status=status.HTTP_200_OK,
        )


def _slack_threads_in_run_window(queryset, run, connection):
    """Historical membership comes from in-range messages, not the latest reply."""
    if not run_activity_period(run.run_request or {}):
        return _apply_run_window(queryset, run, "latest_message_at")
    messages = slack_source_queryset(SlackMessageArtifact).filter(
        connection=connection, channel_id=OuterRef("channel_id"),
    ).filter(Q(thread_ts=OuterRef("thread_ts")) | Q(slack_message_ts=OuterRef("thread_ts")))
    messages = _apply_run_window(messages, run, "posted_at")
    return queryset.filter(Exists(messages))


def _update_slack_filtering_summary(
    *,
    run: ContentFactoryRun,
    organization: Organization,
    connection: ExternalServiceConnection,
    channel_ids: list[str],
    batch_context: Optional[dict] = None,
) -> None:
    queryset = slack_source_queryset(SlackThreadArtifact).filter(
        organization=organization,
        connection=connection,
    )
    if channel_ids or "automatic_source_scope" in (run.run_request or {}) or (run.run_request or {}).get("activity_window_days"):
        queryset = queryset.filter(channel_id__in=channel_ids)
    queryset = _slack_threads_in_run_window(queryset, run, connection)
    summary = {
        "threads_scanned": queryset.count(),
        "classified": queryset.exclude(classified_at__isnull=True).count(),
        "relevant": queryset.filter(relevance_label__in=UPDATE_WORTHY_RELEVANCE_LABELS).count(),
        "ambiguous": queryset.filter(relevance_label=GmailRelevanceLabel.AMBIGUOUS).count(),
        "irrelevant": queryset.filter(relevance_label=GmailRelevanceLabel.IRRELEVANT).count(),
        "needs_extraction": queryset.filter(needs_extraction=True).count(),
        "extracted": queryset.filter(extraction_status=ArtifactProcessingStatus.PROCESSED).count(),
    }
    if batch_context:
        summary["last_batch"] = batch_context

    run_request = dict(run.run_request or {})
    external_context = dict(run_request.get("external_context") or {})
    slack_context = dict(external_context.get("slack") or {})
    slack_context["filtering_summary"] = summary
    external_context["slack"] = slack_context
    run_request["external_context"] = external_context
    run.run_request = run_request
    run.save(update_fields=["run_request", "updated_at"])


class StartupUpdateSlackClassificationBatchView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]

        try:
            (
                run,
                organization,
                _binding,
                profile,
                connection,
                authority,
            ) = _locked_slack_run_context(run_id, request=request)
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="slack_relevance_classification")

        channel_ids = _run_slack_channel_ids(run)
        queryset = slack_source_queryset(SlackThreadArtifact).filter(
            organization=organization,
            connection=connection,
            extraction_status__in=[ArtifactProcessingStatus.PENDING, ArtifactProcessingStatus.HYDRATED],
            relevance_label__in=[GmailRelevanceLabel.PENDING, GmailRelevanceLabel.AMBIGUOUS],
            classified_at__isnull=True,
        )
        if channel_ids or "automatic_source_scope" in (run.run_request or {}) or (run.run_request or {}).get("activity_window_days"):
            queryset = queryset.filter(channel_id__in=channel_ids)
        queryset = _slack_threads_in_run_window(
            queryset.order_by("-heuristic_score", "-latest_message_at", "-updated_at"),
            run,
            connection,
        )

        bundles = []
        hard_filtered_count = 0
        for thread in queryset.iterator(chunk_size=200):
            _score, _reasons, _label, hard_filtered = apply_slack_profile_scoring(profile, thread)
            if hard_filtered:
                hard_filtered_count += 1
                continue
            bundles.append(
                compact_slack_thread_bundle(
                    thread,
                    slack_thread_id=_slack_thread_public_id(thread, authority),
                    activity_period=run_activity_period(run.run_request or {}),
                )
            )
            if len(bundles) >= limit:
                break

        _update_slack_filtering_summary(
            run=run,
            organization=organization,
            connection=connection,
            channel_ids=channel_ids,
            batch_context={
                "stage": "classification_batch",
                "returned": len(bundles),
                "hard_filtered": hard_filtered_count,
            },
        )
        return Response(
            {
                "run": _serialize_run(run, request),
                "count": len(bundles),
                "threads": bundles,
                "hard_filtered_count": hard_filtered_count,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateSlackClassificationResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = SlackClassificationResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            (
                run,
                organization,
                _binding,
                _profile,
                connection,
                authority,
            ) = _locked_slack_run_context(run_id, request=request)
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="slack_relevance_classification")

        updated = 0
        for item in serializer.validated_data["results"]:
            parsed = slack_thread_public_id_matches_authority(
                item["slack_thread_id"],
                authority,
            )
            if parsed is None:
                return Response(
                    {
                        "error": (
                            "Slack thread id is invalid or belongs to a stale "
                            "connector authority."
                        )
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            channel_id, thread_ts = parsed
            thread = get_object_or_404(
                slack_source_queryset(SlackThreadArtifact).select_for_update(),
                organization=organization,
                connection=connection,
                channel_id=channel_id,
                thread_ts=thread_ts,
            )
            label = item["relevance_label"]
            thread.relevance_label = label
            thread.relevance_score = item.get("relevance_score", 0.0)
            thread.relevance_reason = item.get("relevance_reason", "")
            requested_extraction = item.get("needs_extraction")
            if requested_extraction is None:
                requested_extraction = label in {
                    *UPDATE_WORTHY_RELEVANCE_LABELS,
                    GmailRelevanceLabel.AMBIGUOUS,
                }
            thread.needs_extraction = bool(requested_extraction) and label in {
                *UPDATE_WORTHY_RELEVANCE_LABELS,
                GmailRelevanceLabel.AMBIGUOUS,
            }
            thread.extraction_hints = item.get("extraction_hints") or {}
            thread.classified_at = timezone.now()
            if label == GmailRelevanceLabel.IRRELEVANT:
                thread.needs_extraction = False
                thread.extraction_status = ArtifactProcessingStatus.UNSUPPORTED
            elif thread.extraction_status == ArtifactProcessingStatus.UNSUPPORTED:
                thread.extraction_status = ArtifactProcessingStatus.HYDRATED
            thread.save(
                update_fields=[
                    "relevance_label",
                    "relevance_score",
                    "relevance_reason",
                    "needs_extraction",
                    "extraction_hints",
                    "classified_at",
                    "extraction_status",
                    "updated_at",
                ]
            )
            updated += 1

        _update_slack_filtering_summary(
            run=run,
            organization=organization,
            connection=connection,
            channel_ids=_run_slack_channel_ids(run),
            batch_context={"stage": "classification_results", "updated": updated},
        )
        return Response(
            {
                "run": _serialize_run(run, request),
                "updated_count": updated,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateSlackExtractionBatchView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]

        try:
            (
                run,
                organization,
                _binding,
                _profile,
                connection,
                authority,
            ) = _locked_slack_run_context(run_id, request=request)
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="slack_event_extraction")

        channel_ids = _run_slack_channel_ids(run)
        queryset = slack_source_queryset(SlackThreadArtifact).filter(
            organization=organization,
            connection=connection,
            extraction_status__in=[ArtifactProcessingStatus.PENDING, ArtifactProcessingStatus.HYDRATED],
            relevance_label__in=EXTRACTABLE_RELEVANCE_LABELS,
            needs_extraction=True,
        )
        if channel_ids or "automatic_source_scope" in (run.run_request or {}) or (run.run_request or {}).get("activity_window_days"):
            queryset = queryset.filter(channel_id__in=channel_ids)
        queryset = _slack_threads_in_run_window(
            queryset.order_by("-relevance_score", "-heuristic_score", "-latest_message_at", "-updated_at"),
            run,
            connection,
        )[:limit]

        bundles = [
            compact_slack_thread_bundle(
                thread,
                slack_thread_id=_slack_thread_public_id(thread, authority),
                activity_period=run_activity_period(run.run_request or {}),
            )
            for thread in queryset
        ]
        _update_slack_filtering_summary(
            run=run,
            organization=organization,
            connection=connection,
            channel_ids=channel_ids,
            batch_context={"stage": "extraction_batch", "returned": len(bundles)},
        )
        return Response(
            {
                "run": _serialize_run(run, request),
                "count": len(bundles),
                "threads": bundles,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateSlackExtractionResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = SlackExtractionResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            (
                run,
                organization,
                _binding,
                _profile,
                connection,
                authority,
            ) = _locked_slack_run_context(run_id, request=request)
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="slack_event_extraction")

        backups = get_startup_update_run_cancel_backups(run)
        backups_changed = False
        event_count = 0
        metric_count = 0
        for item in serializer.validated_data["results"]:
            slack_thread_id = item["slack_thread_id"]
            parsed = slack_thread_public_id_matches_authority(
                slack_thread_id,
                authority,
            )
            if parsed is None:
                return Response(
                    {
                        "error": (
                            "Slack thread id is invalid or belongs to a stale "
                            "connector authority."
                        )
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            channel_id, thread_ts = parsed
            thread_artifact = get_object_or_404(
                slack_source_queryset(SlackThreadArtifact).select_for_update(),
                organization=organization,
                connection=connection,
                channel_id=channel_id,
                thread_ts=thread_ts,
            )
            thread_artifact.extraction_status = item.get(
                "extraction_status",
                ArtifactProcessingStatus.PROCESSED,
            )
            thread_artifact.extracted_at = timezone.now()
            thread_artifact.last_error = ""
            thread_artifact.save(update_fields=["extraction_status", "extracted_at", "last_error", "updated_at"])

            source_record_ids = list(thread_artifact.source_message_ids or [])
            source_metadata = {
                "source": "slack_thread_extraction",
                "slack_thread_id": slack_thread_id,
                "channel_id": thread_artifact.channel_id,
                "channel_name": thread_artifact.channel_name,
                "thread_ts": thread_artifact.thread_ts,
                "slack_connection_id": authority.connection_id,
                "slack_oauth_generation": authority.oauth_generation,
            }

            for event_data in item.get("events", []):
                existing_event = StartupEvent.objects.filter(
                    organization=organization,
                    canonical_key=event_data["canonical_key"],
                ).first()
                if existing_event is not None:
                    backups_changed = _backup_event_if_needed(run, existing_event, backups) or backups_changed
                StartupEvent.objects.update_or_create(
                    organization=organization,
                    canonical_key=event_data["canonical_key"],
                    defaults={
                        "run": run,
                        "event_type": event_data["event_type"],
                        "title": event_data["title"],
                        "summary": event_data.get("summary", ""),
                        "event_date": event_data.get("event_date"),
                        "month_bucket": event_data["month_bucket"],
                        "date_precision": event_data.get("date_precision"),
                        "sentiment": event_data.get("sentiment", ""),
                        "investor_importance": event_data.get("investor_importance", 3),
                        "quantitative_facts": event_data.get("quantitative_facts", []),
                        "evidence_message_ids": event_data.get("evidence_message_ids", []),
                        "evidence_attachment_ids": event_data.get("evidence_attachment_ids", []),
                        "source_thread_ids": list(
                            dict.fromkeys(
                                [
                                    slack_thread_id,
                                    *(event_data.get("source_thread_ids") or []),
                                ]
                            )
                        ),
                        "confidence": event_data.get("confidence", 0.0),
                        "status": event_data.get("status", "open"),
                        "needs_review": bool(event_data.get("needs_review", False)),
                        "merge_notes": event_data.get("merge_notes", ""),
                    },
                )
                event_count += 1

            for metric_data in item.get("metrics", []):
                existing_metric = StartupMetricObservation.objects.filter(
                    organization=organization,
                    source_provider="slack",
                    metric_key=metric_data["metric_key"],
                    period_month=metric_data["period_month"],
                    value_text=metric_data["value_text"],
                ).first()
                if existing_metric is not None:
                    backups_changed = _backup_metric_if_needed(run, existing_metric, backups) or backups_changed
                StartupMetricObservation.objects.update_or_create(
                    organization=organization,
                    source_thread=None,
                    source_provider="slack",
                    metric_key=metric_data["metric_key"],
                    period_month=metric_data["period_month"],
                    value_text=metric_data["value_text"],
                    defaults={
                        "run": run,
                        "metric_name": metric_data["metric_name"],
                        "value_number": metric_data.get("value_number"),
                        "unit": metric_data.get("unit", ""),
                        "observed_at": metric_data.get("observed_at"),
                        "confidence": metric_data.get("confidence", 0.0),
                        "evidence_message_ids": metric_data.get("evidence_message_ids", []),
                        "evidence_attachment_ids": metric_data.get("evidence_attachment_ids", []),
                        "source_record_ids": source_record_ids,
                        "source_metadata": source_metadata,
                        "summary": metric_data.get("summary", ""),
                    },
                )
                metric_count += 1

        if backups_changed:
            set_startup_update_run_cancel_backups(run, backups)
            run.save(update_fields=["result", "updated_at"])

        return Response(
            {
                "run": _serialize_run(run, request),
                "event_count": event_count,
                "metric_count": metric_count,
            },
            status=status.HTTP_200_OK,
        )


def _linear_project_public_id(project: LinearProjectArtifact) -> str:
    return f"linear:project:{project.linear_project_id}"


def _linear_project_from_public_id(linear_project_id: str) -> str:
    raw = str(linear_project_id or "").strip()
    prefix = "linear:project:"
    if raw.startswith(prefix):
        return raw[len(prefix):]
    return raw


def _run_linear_project_ids(run: ContentFactoryRun) -> list[str]:
    raw_project_ids = (run.run_request or {}).get("linear_project_ids") or []
    if not isinstance(raw_project_ids, (list, tuple)):
        return []
    return [str(item or "").strip() for item in raw_project_ids if str(item or "").strip()]


def _update_linear_filtering_summary(
    *,
    run: ContentFactoryRun,
    organization: Organization,
    project_ids: list[str],
    batch_context: Optional[dict] = None,
) -> None:
    queryset = LinearProjectArtifact.objects.filter(organization=organization)
    if project_ids:
        queryset = queryset.filter(linear_project_id__in=project_ids)
    summary = {
        "projects_scanned": queryset.count(),
        "classified": queryset.exclude(classified_at__isnull=True).count(),
        "relevant": queryset.filter(relevance_label__in=UPDATE_WORTHY_RELEVANCE_LABELS).count(),
        "ambiguous": queryset.filter(relevance_label=GmailRelevanceLabel.AMBIGUOUS).count(),
        "irrelevant": queryset.filter(relevance_label=GmailRelevanceLabel.IRRELEVANT).count(),
        "needs_extraction": queryset.filter(needs_extraction=True).count(),
        "extracted": queryset.filter(extraction_status=ArtifactProcessingStatus.PROCESSED).count(),
    }
    if batch_context:
        summary["last_batch"] = batch_context

    run_request = dict(run.run_request or {})
    external_context = dict(run_request.get("external_context") or {})
    linear_context = dict(external_context.get("linear") or {})
    linear_context["filtering_summary"] = summary
    external_context["linear"] = linear_context
    run_request["external_context"] = external_context
    run.run_request = run_request
    run.save(update_fields=["run_request", "updated_at"])


def _linear_rate_limit_page(connection, exc):
    """Retain the existing rate-limit receipt shape and retry hint."""
    return {
        "connectionId": connection.id, "connection_id": connection.id,
        "provider": "linear", "status": "rate_limited",
        "projectsSynced": 0, "projects_synced": 0,
        "issuesSynced": 0, "issues_synced": 0,
        "updatesSynced": 0, "updates_synced": 0,
        "projects": [], "has_more": True,
        "retry_after_seconds": exc.retry_after_seconds,
    }


def _sync_linear_backfill_slice(connection, *, run_id, project_ids, include_unselected):
    """Aggregate bounded project work while retaining the final legacy context."""
    deadline = time.monotonic() + 20
    aggregate = None
    last_page = None
    projects_done = 0
    for _ in range(10):
        try:
            page = sync_linear_connection_page(connection, run_id=run_id,
                project_ids=project_ids, include_unselected=include_unselected)
        except ConnectorRateLimitError as exc:
            if aggregate is None:
                raise
            last_page = _linear_rate_limit_page(connection, exc)
            aggregate.update(status="rate_limited", has_more=True,
                retry_after_seconds=exc.retry_after_seconds)
            return aggregate, last_page
        last_page = page
        totals = {}
        for camel, snake in (("projectsSynced", "projects_synced"), ("issuesSynced", "issues_synced"),
                ("updatesSynced", "updates_synced"), ("membersSynced", "members_synced")):
            value = int((aggregate or {}).get(snake, (aggregate or {}).get(camel, 0)) or 0)
            value += int(page.get(snake, page.get(camel, 0)) or 0)
            totals[camel] = totals[snake] = value
        projects = [*((aggregate or {}).get("projects") or []), *(page.get("projects") or [])]
        aggregate = {**(aggregate or {}), **page, **totals, "projects": projects}
        projects_done = aggregate["projects_synced"]
        if not page.get("has_more") or projects_done >= 10 or time.monotonic() >= deadline:
            break
    return aggregate, last_page


class StartupUpdateLinearBackfillView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="linear_backfill")

        project_ids = _run_linear_project_ids(run)
        from integrations.services.source_accounts import connection_for_run
        connection = connection_for_run(run, binding.user, organization, "linear")
        if connection is None:
            return Response({"error": "Linear is not connected."}, status=status.HTTP_400_BAD_REQUEST)

        if not project_ids and "automatic_source_scope" not in (run.run_request or {}):
            project_ids = [
                selection.linear_project_id
                for selection in LinearProjectSelection.objects.filter(
                    connection=connection,
                    selected=True,
                )
            ]
        try:
            sync_result, context_page = _sync_linear_backfill_slice(
                connection,
                run_id=run.run_id,
                project_ids=project_ids,
                include_unselected="automatic_source_scope" in (run.run_request or {}),
            )
        except ConnectorRateLimitError as exc:
            sync_result = context_page = _linear_rate_limit_page(connection, exc)
        except ConnectorConfigurationError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except ConnectorOAuthError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except requests.RequestException as exc:
            return Response(
                {
                    "error": "Linear backfill timed out or failed while contacting Linear.",
                    "detail": str(exc),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        run_request = dict(run.run_request or {})
        run_request["linear_project_ids"] = project_ids
        if run_request.get("narrative_period") and not sync_result.get("has_more") and "linear" not in run_request.get("activity_prepared_sources", []):
            from startup_updates.activity_scope import linear_project_has_activity, prepare_activity_classification
            artifacts = LinearProjectArtifact.objects.filter(connection=connection, linear_project_id__in=project_ids)
            recent_ids = [project.pk for project in artifacts if linear_project_has_activity(project, run_request.get("narrative_period"))]
            run_request = prepare_activity_classification(run_request, "linear", artifacts.filter(pk__in=recent_ids))
        external_context = dict(run_request.get("external_context") or {})
        linear_context = dict(external_context.get("linear") or {})
        linear_context["selected_project_ids"] = project_ids
        # Curation consumes this context. Keep its last single-page value
        # byte-identical to the old one-project endpoint, not the aggregate.
        linear_context["last_sync"] = context_page
        external_context["linear"] = linear_context
        run_request["external_context"] = external_context
        run.run_request = run_request
        run.save(update_fields=["run_request", "updated_at"])

        return Response(
            {
                "run": _serialize_run(run, request),
                **sync_result,
                "has_more": bool(sync_result.get("has_more")),
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateLinearClassificationBatchView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="linear_relevance_classification")

        project_ids = _run_linear_project_ids(run)
        queryset = LinearProjectArtifact.objects.filter(
            organization=organization,
            extraction_status__in=[ArtifactProcessingStatus.PENDING, ArtifactProcessingStatus.HYDRATED],
            relevance_label__in=[GmailRelevanceLabel.PENDING, GmailRelevanceLabel.AMBIGUOUS],
            classified_at__isnull=True,
        )
        if project_ids or "automatic_source_scope" in (run.run_request or {}) or (run.run_request or {}).get("activity_window_days"):
            queryset = queryset.filter(linear_project_id__in=project_ids)
        queryset = queryset.order_by("-updated_at", "name")

        bundles = []
        for project in queryset.iterator(chunk_size=200):
            bundle = compact_linear_project_bundle(project, activity_period=run_activity_period(run.run_request or {}))
            if bundle.get("has_period_activity", True):
                bundles.append(bundle)
            if len(bundles) >= limit:
                break
        _update_linear_filtering_summary(
            run=run,
            organization=organization,
            project_ids=project_ids,
            batch_context={"stage": "classification_batch", "returned": len(bundles)},
        )
        return Response(
            {
                "run": _serialize_run(run, request),
                "count": len(bundles),
                "projects": bundles,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateLinearClassificationResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = LinearClassificationResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="linear_relevance_classification")

        updated = 0
        for item in serializer.validated_data["results"]:
            project_id = _linear_project_from_public_id(item["linear_project_id"])
            project = get_object_or_404(
                LinearProjectArtifact,
                organization=organization,
                linear_project_id=project_id,
            )
            label = item["relevance_label"]
            project.relevance_label = label
            project.relevance_score = item.get("relevance_score", 0.0)
            project.relevance_reason = item.get("relevance_reason", "")
            requested_extraction = item.get("needs_extraction")
            if requested_extraction is None:
                requested_extraction = label in {
                    *UPDATE_WORTHY_RELEVANCE_LABELS,
                    GmailRelevanceLabel.AMBIGUOUS,
                }
            project.needs_extraction = bool(requested_extraction) and label in {
                *UPDATE_WORTHY_RELEVANCE_LABELS,
                GmailRelevanceLabel.AMBIGUOUS,
            }
            project.extraction_hints = item.get("extraction_hints") or {}
            project.classified_at = timezone.now()
            if label == GmailRelevanceLabel.IRRELEVANT:
                project.needs_extraction = False
                project.extraction_status = ArtifactProcessingStatus.UNSUPPORTED
            elif project.extraction_status == ArtifactProcessingStatus.UNSUPPORTED:
                project.extraction_status = ArtifactProcessingStatus.HYDRATED
            project.save(
                update_fields=[
                    "relevance_label",
                    "relevance_score",
                    "relevance_reason",
                    "needs_extraction",
                    "extraction_hints",
                    "classified_at",
                    "extraction_status",
                    "updated_at",
                ]
            )
            updated += 1

        _update_linear_filtering_summary(
            run=run,
            organization=organization,
            project_ids=_run_linear_project_ids(run),
            batch_context={"stage": "classification_results", "updated": updated},
        )
        return Response(
            {
                "run": _serialize_run(run, request),
                "updated_count": updated,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateLinearExtractionBatchView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="linear_event_extraction")

        project_ids = _run_linear_project_ids(run)
        queryset = LinearProjectArtifact.objects.filter(
            organization=organization,
            extraction_status__in=[ArtifactProcessingStatus.PENDING, ArtifactProcessingStatus.HYDRATED],
            relevance_label__in=EXTRACTABLE_RELEVANCE_LABELS,
            needs_extraction=True,
        )
        if project_ids or "automatic_source_scope" in (run.run_request or {}) or (run.run_request or {}).get("activity_window_days"):
            queryset = queryset.filter(linear_project_id__in=project_ids)
        queryset = queryset.order_by("-relevance_score", "-updated_at", "name")

        bundles = []
        for project in queryset.iterator(chunk_size=200):
            bundle = compact_linear_project_bundle(project, activity_period=run_activity_period(run.run_request or {}))
            if bundle.get("has_period_activity", True):
                bundles.append(bundle)
            if len(bundles) >= limit:
                break
        _update_linear_filtering_summary(
            run=run,
            organization=organization,
            project_ids=project_ids,
            batch_context={"stage": "extraction_batch", "returned": len(bundles)},
        )
        return Response(
            {
                "run": _serialize_run(run, request),
                "count": len(bundles),
                "projects": bundles,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateLinearExtractionResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = LinearExtractionResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="linear_event_extraction")

        backups = get_startup_update_run_cancel_backups(run)
        backups_changed = False
        event_count = 0
        metric_count = 0
        for item in serializer.validated_data["results"]:
            project_id = _linear_project_from_public_id(item["linear_project_id"])
            project_artifact = get_object_or_404(
                LinearProjectArtifact,
                organization=organization,
                linear_project_id=project_id,
            )
            project_public_id = _linear_project_public_id(project_artifact)
            project_artifact.extraction_status = item.get(
                "extraction_status",
                ArtifactProcessingStatus.PROCESSED,
            )
            project_artifact.extracted_at = timezone.now()
            project_artifact.last_error = ""
            project_artifact.save(update_fields=["extraction_status", "extracted_at", "last_error", "updated_at"])

            source_record_ids = list(project_artifact.source_record_ids or []) or [project_public_id]
            source_metadata = {
                "source": "linear_project_extraction",
                "linear_project_id": project_public_id,
                "project_id": project_artifact.linear_project_id,
                "project_name": project_artifact.name,
            }

            for event_data in item.get("events", []):
                existing_event = StartupEvent.objects.filter(
                    organization=organization,
                    canonical_key=event_data["canonical_key"],
                ).first()
                if existing_event is not None:
                    backups_changed = _backup_event_if_needed(run, existing_event, backups) or backups_changed
                evidence_ids = event_data.get("evidence_message_ids", []) or source_record_ids
                StartupEvent.objects.update_or_create(
                    organization=organization,
                    canonical_key=event_data["canonical_key"],
                    defaults={
                        "run": run,
                        "event_type": event_data["event_type"],
                        "title": event_data["title"],
                        "summary": event_data.get("summary", ""),
                        "event_date": event_data.get("event_date"),
                        "month_bucket": event_data["month_bucket"],
                        "date_precision": event_data.get("date_precision"),
                        "sentiment": event_data.get("sentiment", ""),
                        "investor_importance": event_data.get("investor_importance", 3),
                        "quantitative_facts": event_data.get("quantitative_facts", []),
                        "evidence_message_ids": evidence_ids,
                        "evidence_attachment_ids": event_data.get("evidence_attachment_ids", []),
                        "source_thread_ids": event_data.get("source_thread_ids", []) or [project_public_id],
                        "confidence": event_data.get("confidence", 0.0),
                        "status": event_data.get("status", "open"),
                        "needs_review": bool(event_data.get("needs_review", False)),
                        "merge_notes": event_data.get("merge_notes", ""),
                    },
                )
                event_count += 1

            for metric_data in item.get("metrics", []):
                existing_metric = StartupMetricObservation.objects.filter(
                    organization=organization,
                    source_provider=ExternalServiceProvider.LINEAR,
                    metric_key=metric_data["metric_key"],
                    period_month=metric_data["period_month"],
                    value_text=metric_data["value_text"],
                ).first()
                if existing_metric is not None:
                    backups_changed = _backup_metric_if_needed(run, existing_metric, backups) or backups_changed
                evidence_ids = metric_data.get("evidence_message_ids", []) or source_record_ids
                StartupMetricObservation.objects.update_or_create(
                    organization=organization,
                    source_thread=None,
                    source_provider=ExternalServiceProvider.LINEAR,
                    metric_key=metric_data["metric_key"],
                    period_month=metric_data["period_month"],
                    value_text=metric_data["value_text"],
                    defaults={
                        "run": run,
                        "metric_name": metric_data["metric_name"],
                        "value_number": metric_data.get("value_number"),
                        "unit": metric_data.get("unit", ""),
                        "observed_at": metric_data.get("observed_at"),
                        "confidence": metric_data.get("confidence", 0.0),
                        "evidence_message_ids": evidence_ids,
                        "evidence_attachment_ids": metric_data.get("evidence_attachment_ids", []),
                        "source_record_ids": source_record_ids,
                        "source_metadata": source_metadata,
                        "summary": metric_data.get("summary", ""),
                    },
                )
                metric_count += 1

        if backups_changed:
            set_startup_update_run_cancel_backups(run, backups)
            run.save(update_fields=["result", "updated_at"])

        return Response(
            {
                "run": _serialize_run(run, request),
                "event_count": event_count,
                "metric_count": metric_count,
            },
            status=status.HTTP_200_OK,
        )


def _latest_notion_connection(user, organization: Organization):
    connection = latest_external_connection_for_startup(
        user=user,
        organization=organization,
        provider=ExternalServiceProvider.NOTION,
    )
    if connection is not None and connection.organization_id != organization.id:
        connection.organization = organization
        connection.save(update_fields=["organization", "updated_at"])
    return connection


def _notion_headers(connection) -> dict[str, str]:
    token = str(connection.access_token or "").strip()
    return {
        "Authorization": f"Bearer {token}",
        "Notion-Version": str(getattr(settings, "NOTION_API_VERSION", "2026-03-11")),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _notion_plain_text(rich_text: Any) -> str:
    if not isinstance(rich_text, list):
        return ""
    parts = []
    for item in rich_text:
        if not isinstance(item, dict):
            continue
        text_payload = item.get("text") if isinstance(item.get("text"), dict) else {}
        parts.append(str(item.get("plain_text") or text_payload.get("content") or ""))
    return "".join(parts).strip()


def _notion_page_title(page: dict[str, Any]) -> str:
    properties = page.get("properties") if isinstance(page.get("properties"), dict) else {}
    for prop in properties.values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            title = _notion_plain_text(prop.get("title"))
            if title:
                return title
    return str(page.get("title") or page.get("id") or "Untitled Notion page").strip()


def _notion_block_text(block: dict[str, Any]) -> Tuple[str, Optional[str]]:
    block_type = str(block.get("type") or "")
    payload = block.get(block_type) if isinstance(block.get(block_type), dict) else {}
    text = _notion_plain_text(payload.get("rich_text"))
    if block_type == "table_row":
        text = " | ".join(_notion_plain_text(cell) for cell in payload.get("cells", []))
    if not text and block_type == "child_page":
        text = str(payload.get("title") or "").strip()
    heading = text if block_type in {"heading_1", "heading_2", "heading_3"} and text else None
    return text, heading


def _fetch_notion_children(connection, block_id: str, *, max_blocks: Optional[int] = None) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    cursor = None
    seen_cursors = set()
    while max_blocks is None or len(blocks) < max_blocks:
        params = {"page_size": 100 if max_blocks is None else min(100, max_blocks - len(blocks))}
        if cursor:
            params["start_cursor"] = cursor
        response = requests.get(
            f"https://api.notion.com/v1/blocks/{block_id}/children",
            headers=_notion_headers(connection),
            params=params,
            timeout=(3, 20),
        )
        response.raise_for_status()
        payload = response.json()
        results = payload.get("results") if isinstance(payload.get("results"), list) else []
        blocks.extend(item for item in results if isinstance(item, dict))
        if not payload.get("has_more"):
            break
        cursor = payload.get("next_cursor")
        if not cursor or cursor in seen_cursors:
            raise ValueError("Notion pagination did not advance; source coverage is incomplete.")
        seen_cursors.add(cursor)
    return blocks


def _build_notion_page_bundle(connection, page: dict[str, Any]) -> dict[str, Any]:
    page_id = str(page.get("id") or "").strip()
    title = _notion_page_title(page)
    visited = {page_id}
    parents = [iter(_fetch_notion_children(connection, page_id))] if page_id else []
    text_lines = [title]
    source_block_ids: list[str] = []
    heading_path: list[str] = []
    omitted = 0
    while parents:
        block = next(parents[-1], None)
        if block is None:
            parents.pop()
            continue
        text, heading = _notion_block_text(block)
        block_id = str(block.get("id") or "").strip()
        if block_id:
            source_block_ids.append(f"notion:block:{block_id}")
        else:
            omitted += 1
        if heading:
            heading_path = [heading]
        if text:
            text_lines.append(text)
        if block.get("has_children") and block_id:
            if block_id in visited:
                raise ValueError("Notion block hierarchy contains a cycle.")
            visited.add(block_id)
            parents.append(iter(_fetch_notion_children(connection, block_id)))
    cleaned_text = "\n".join(line for line in text_lines if line).strip()
    haystack = f"{title}\n{cleaned_text}".lower()
    reasons = []
    score = 20
    if any(term in haystack for term in HIGH_SIGNAL_TERMS):
        score += 40
        reasons.append("matched_high_signal_term")
    if any(term in haystack for term in ("ask", "risk", "blocked", "launched", "shipped", "customer", "investor")):
        score += 25
        reasons.append("matched_update_signal")
    parent = page.get("parent") if isinstance(page.get("parent"), dict) else {}
    return {
        "notion_page_id": page_id,
        "notion_chunk_id": f"{page_id}:main" if page_id else "",
        "url": str(page.get("url") or ""),
        "title": title,
        "ancestor_path": [],
        "parent_data_source": parent,
        "properties": page.get("properties") if isinstance(page.get("properties"), dict) else {},
        "created_time": page.get("created_time"),
        "last_edited_time": page.get("last_edited_time"),
        "section_heading_path": heading_path,
        "source_block_ids": source_block_ids,
        "cleaned_text": cleaned_text,
        "heuristic_score": min(score, 100),
        "heuristic_reasons": reasons,
        "relevance_label": GmailRelevanceLabel.PENDING,
        "relevance_score": 0.0,
        "relevance_reason": "",
        "extraction_hints": {},
        "omitted_block_count": omitted,
        "compression_notes": ["Complete paginated block tree, including nested blocks and tables."],
    }


def _get_notion_run_store(connection, run_id: str) -> dict[str, Any]:
    cursor = connection.sync_cursor if isinstance(connection.sync_cursor, dict) else {}
    run_stores = cursor.get("startup_update_runs") if isinstance(cursor.get("startup_update_runs"), dict) else {}
    store = run_stores.get(run_id) if isinstance(run_stores.get(run_id), dict) else {}
    store.setdefault("pages", [])
    store.setdefault("classifications", {})
    store.setdefault("extracted_chunk_ids", [])
    return store


def _save_notion_run_store(connection, run_id: str, store: dict[str, Any]) -> None:
    cursor = dict(connection.sync_cursor or {})
    run_stores = dict(cursor.get("startup_update_runs") or {})
    run_stores[run_id] = store
    cursor["startup_update_runs"] = run_stores
    cursor["startup_update_index_partial"] = bool(store.get("index_partial", False))
    connection.sync_cursor = cursor
    connection.last_synced_at = timezone.now()
    connection.last_error = ""
    connection.save(update_fields=["sync_cursor", "last_synced_at", "last_error", "updated_at"])


def notion_results_reached_before_period(results, period):
    """True once a search page (newest edits first) reaches pages older than the month.

    Every later page was last edited even earlier, so it cannot hold anything
    from the reporting month; the backfill stops instead of walking the whole
    workspace.
    """
    window = activity_window(period) if period else None
    if not window:
        return False
    for page in results:
        edited = parse_datetime(str((page or {}).get("last_edited_time") or "")) if isinstance(page, dict) else None
        if edited is not None and edited.tzinfo is not None and edited < window[0]:
            return True
    return False


def _notion_pipeline_connection(run, user, organization):
    from integrations.services.source_accounts import connection_for_run
    from startup_updates.receipt_rows import enabled
    if enabled(run, "notion"):
        return connection_for_run(run, user, organization, "notion", lock_for_index=True)
    return connection_for_run(run, user, organization, "notion")


class StartupUpdateNotionBackfillView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="notion_backfill")

        connection = _notion_pipeline_connection(run, binding.user, organization)
        pin = (run.run_request or {}).get("notion_connection_id")
        if pin and (connection is None or str(connection.pk) != str(pin)):
            return Response({"error": "source_authority_changed", "detail": "Notion changed. Recheck the connection before continuing."}, status=409)
        if connection is None:
            return Response({"error": "Notion is not connected."}, status=status.HTTP_400_BAD_REQUEST)
        if not str(connection.access_token or "").strip():
            return Response({"error": "Notion connection is missing an access token."}, status=status.HTTP_400_BAD_REQUEST)

        from startup_updates.receipt_rows import enabled
        if enabled(run, "notion"):
            from startup_updates.notion_collection import NotionCollection
            result = NotionCollection(run, connection).advance()
            return Response({"run": _serialize_run(run, request), **result})

        store = _get_notion_run_store(connection, run.run_id)
        cursor = store.get("next_cursor")
        body: dict[str, Any] = {
            "filter": {"property": "object", "value": "page"},
            "sort": {"direction": "descending", "timestamp": "last_edited_time"},
            "page_size": int(getattr(settings, "NOTION_SYNC_PAGE_LIMIT", 20) or 20),
        }
        if cursor:
            body["start_cursor"] = cursor
        try:
            response = requests.post(
                "https://api.notion.com/v1/search",
                headers=_notion_headers(connection),
                json=body,
                timeout=(3, 20),
            )
            if response.status_code == 429:
                retry_after = int(response.headers.get("Retry-After") or 1)
                return Response(
                    {
                        "run": _serialize_run(run, request),
                        "provider": "notion",
                        "status": "rate_limited",
                        "has_more": True,
                        "retry_after_seconds": retry_after,
                        "pages_synced": 0,
                        "chunks_indexed": len(store.get("pages") or []),
                        "index_partial": True,
                        "warnings": ["notion_rate_limited"],
                    },
                    status=status.HTTP_200_OK,
                )
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            connection.last_error = str(exc) or "Notion sync failed."
            connection.save(update_fields=["last_error", "updated_at"])
            return Response(
                {"error": "Notion backfill failed while contacting Notion.", "detail": str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        existing_by_chunk = {
            str(page.get("notion_chunk_id") or ""): page
            for page in store.get("pages", [])
            if isinstance(page, dict) and message_in_activity_window(page, run_activity_period(run.run_request or {}))
        }
        pages_synced = 0
        warnings: list[str] = []
        for page in payload.get("results") or []:
            if not isinstance(page, dict):
                continue
            from startup_updates.activity_scope import cached_notion_month_version
            period = run_activity_period(run.run_request or {})
            cached_pages = (connection.sync_cursor or {}).get("reporting_page_versions", {})
            historical_bundle = None
            if not message_in_activity_window(page, period):
                historical_bundle = cached_notion_month_version(page, cached_pages, period)
                if historical_bundle is None:
                    continue
            try:
                from startup_updates.evidence_contract import content_hash
                version_key = content_hash({"page": page, "extractor": "notion-block-tree-v2"})
                cached_pages = (connection.sync_cursor or {}).get("reporting_page_versions", {})
                bundle = historical_bundle or cached_pages.get(version_key) or _build_notion_page_bundle(connection, page)
                if historical_bundle is not None:
                    version_key = content_hash({"retained_period_bundle": historical_bundle})
                if version_key not in cached_pages:
                    connection.sync_cursor = {**(connection.sync_cursor or {}), "reporting_page_versions": {**cached_pages, version_key: bundle}}
                bundle = {**bundle, "source_version": version_key}
                _, period_end = _get_run_window_bounds(run)
                edited_at = parse_datetime(str(bundle.get("last_edited_time") or ""))
                if edited_at and period_end and edited_at > period_end:
                    bundle["temporal_warning"] = "Document edited after this reporting period. Historical contents are unavailable; explicitly dated retrospective claims require review."

            except (requests.RequestException, ValueError) as exc:
                warnings.append(f"notion_page_children_failed:{page.get('id')}")
                bundle = {
                    "notion_page_id": str(page.get("id") or ""),
                    "notion_chunk_id": f"{page.get('id')}:main",
                    "url": str(page.get("url") or ""),
                    "title": _notion_page_title(page),
                    "ancestor_path": [],
                    "parent_data_source": page.get("parent") if isinstance(page.get("parent"), dict) else {},
                    "properties": page.get("properties") if isinstance(page.get("properties"), dict) else {},
                    "created_time": page.get("created_time"),
                    "last_edited_time": page.get("last_edited_time"),
                    "section_heading_path": [],
                    "source_block_ids": [],
                    "cleaned_text": _notion_page_title(page),
                    "heuristic_score": 10,
                    "heuristic_reasons": ["notion_children_fetch_failed"],
                    "relevance_label": GmailRelevanceLabel.PENDING,
                    "relevance_score": 0.0,
                    "relevance_reason": "",
                    "extraction_hints": {},
                    "omitted_block_count": 0,
                    "compression_notes": [str(exc)[:200]],
                }
            text = str(bundle.get("cleaned_text") or "")
            # Overlap retains dates/headings at a chunk boundary.
            for offset in range(0, max(len(text), 1), 15600):
                chunk_id = f"{bundle['notion_page_id']}:{offset // 15600}"
                existing_by_chunk[chunk_id] = {**bundle, "notion_chunk_id": chunk_id,
                    "cleaned_text": text[offset:offset + 16000], "chunk_index": offset // 15600,
                    "chunk_count": max(1, (len(text) + 15599) // 15600)}
            pages_synced += 1

        has_more = bool(payload.get("has_more")) and not notion_results_reached_before_period(
            payload.get("results") or [], run_activity_period(run.run_request or {}))
        store["pages"] = list(existing_by_chunk.values())
        store["next_cursor"] = payload.get("next_cursor") if has_more else None
        store["index_partial"] = has_more
        _save_notion_run_store(connection, run.run_id, store)

        run_request = dict(run.run_request or {})
        run_request["notion_connection_id"] = connection.id
        external_context = dict(run_request.get("external_context") or {})
        notion_context = dict(external_context.get("notion") or {})
        notion_context.update(
            {
                "connection_id": connection.id,
                "workspace": connection.account_label,
                "scope": "selected_month",
                "source_period": run_activity_period(run_request),
                "index_partial": bool(store.get("index_partial")),
                "pages_indexed": len(store.get("pages") or []),
                "warnings": list(dict.fromkeys([*(notion_context.get("warnings") or []), *warnings])),
            }
        )
        external_context["notion"] = notion_context
        run_request["external_context"] = external_context
        run.run_request = run_request
        run.save(update_fields=["run_request", "updated_at"])

        return Response(
            {
                "run": _serialize_run(run, request),
                "provider": "notion",
                "status": "ok",
                "pages_synced": pages_synced,
                "pagesSynced": pages_synced,
                "chunks_indexed": len(store.get("pages") or []),
                "chunksIndexed": len(store.get("pages") or []),
                "has_more": has_more,
                "index_partial": bool(store.get("index_partial")),
                "indexPartial": bool(store.get("index_partial")),
                "warnings": warnings,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateNotionClassificationBatchView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]
        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="notion_relevance_classification")
        connection = _notion_pipeline_connection(run, binding.user, organization)
        pin = (run.run_request or {}).get("notion_connection_id")
        if pin and (connection is None or str(connection.pk) != str(pin)):
            return Response({"error": "source_authority_changed", "detail": "Notion changed. Recheck the connection before continuing."}, status=409)
        if connection is None:
            return Response({"error": "Notion is not connected."}, status=status.HTTP_400_BAD_REQUEST)
        from startup_updates.notion_index import NotionRunIndex
        index = NotionRunIndex.for_run(run, connection)
        store = {} if index else _get_notion_run_store(connection, run.run_id)
        if index:
            pages = list(index.batch("unclassified", limit))
            return Response({"run": _serialize_run(run, request), "count": len(pages), "pages": pages})
        classifications = store.get("classifications") or {}
        pages = [
            page
            for page in store.get("pages", [])
            if isinstance(page, dict) and message_in_activity_window(page, run_activity_period(run.run_request or {})) and page.get("notion_chunk_id") not in classifications
        ][:limit]
        return Response({"run": _serialize_run(run, request), "count": len(pages), "pages": pages}, status=status.HTTP_200_OK)


class StartupUpdateNotionClassificationResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = NotionClassificationResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="notion_relevance_classification")
        connection = _notion_pipeline_connection(run, binding.user, organization)
        pin = (run.run_request or {}).get("notion_connection_id")
        if pin and (connection is None or str(connection.pk) != str(pin)):
            return Response({"error": "source_authority_changed", "detail": "Notion changed. Recheck the connection before continuing."}, status=409)
        if connection is None:
            return Response({"error": "Notion is not connected."}, status=status.HTTP_400_BAD_REQUEST)
        from startup_updates.notion_index import NotionRunIndex
        index = NotionRunIndex.for_run(run, connection)
        store = {} if index else _get_notion_run_store(connection, run.run_id)
        classifications = dict(store.get("classifications") or {})
        updated = 0
        for item in serializer.validated_data["results"]:
            chunk_id = item.get("notion_chunk_id") or f"{item['notion_page_id']}:main"
            classification = {
                **item,
                "notion_chunk_id": chunk_id,
                "extraction_hints": {
                    "important_block_ids": item.get("important_block_ids") or [],
                    "extraction_hint": item.get("extraction_hint", ""),
                },
            }
            if index:
                index.classify(chunk_id, classification, EXTRACTABLE_RELEVANCE_LABELS)
            else:
                classifications[chunk_id] = classification
            updated += 1
        if not index:
            store["classifications"] = classifications
            _save_notion_run_store(connection, run.run_id, store)
        return Response({"run": _serialize_run(run, request), "updated_count": updated}, status=status.HTTP_200_OK)


class StartupUpdateNotionExtractionBatchView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]
        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="notion_event_extraction")
        connection = _notion_pipeline_connection(run, binding.user, organization)
        pin = (run.run_request or {}).get("notion_connection_id")
        if pin and (connection is None or str(connection.pk) != str(pin)):
            return Response({"error": "source_authority_changed", "detail": "Notion changed. Recheck the connection before continuing."}, status=409)
        if connection is None:
            return Response({"error": "Notion is not connected."}, status=status.HTTP_400_BAD_REQUEST)
        from startup_updates.notion_index import NotionRunIndex
        index = NotionRunIndex.for_run(run, connection)
        store = {} if index else _get_notion_run_store(connection, run.run_id)
        classifications = store.get("classifications") or {}
        extracted = set(store.get("extracted_chunk_ids") or [])
        pages = []
        for page in index.batch("extract", limit) if index else store.get("pages", []):
            if not isinstance(page, dict) or not message_in_activity_window(page, run_activity_period(run.run_request or {})):
                continue
            chunk_id = page.get("notion_chunk_id")
            classification = page if index else classifications.get(chunk_id) or {}
            label = classification.get("relevance_label")
            if chunk_id in extracted:
                continue
            if label not in EXTRACTABLE_RELEVANCE_LABELS:
                continue
            if not bool(classification.get("needs_extraction", True)):
                continue
            page = dict(page)
            page["relevance_label"] = label
            page["relevance_score"] = classification.get("relevance_score", 0.0)
            page["relevance_reason"] = classification.get("relevance_reason", "")
            page["extraction_hints"] = classification.get("extraction_hints") or {}
            from startup_updates.source_evidence import stage_source
            staged = stage_source(run, "notion", chunk_id, page)
            if staged is not None:
                pages.append(staged)
            if len(pages) >= limit:
                break
        run.save(update_fields=["result", "updated_at"])
        return Response({"run": _serialize_run(run, request), "count": len(pages), "pages": pages}, status=status.HTTP_200_OK)


class StartupUpdateNotionExtractionResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = NotionExtractionResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="notion_event_extraction")
        connection = _notion_pipeline_connection(run, binding.user, organization)
        pin = (run.run_request or {}).get("notion_connection_id")
        if pin and (connection is None or str(connection.pk) != str(pin)):
            return Response({"error": "source_authority_changed", "detail": "Notion changed. Recheck the connection before continuing."}, status=409)
        if connection is None:
            return Response({"error": "Notion is not connected."}, status=status.HTTP_400_BAD_REQUEST)
        from startup_updates.notion_index import NotionRunIndex
        index = NotionRunIndex.for_run(run, connection)
        store = {} if index else _get_notion_run_store(connection, run.run_id)
        extracted = set(store.get("extracted_chunk_ids") or [])
        backups = get_startup_update_run_cancel_backups(run)
        backups_changed = False
        event_count = 0
        metric_count = 0
        for item in serializer.validated_data["results"]:
            chunk_id = item.get("notion_chunk_id") or f"{item['notion_page_id']}:main"
            from startup_updates.source_evidence import complete_source
            complete_source(run, "notion", chunk_id, item)
            source_record_ids = [f"notion:page:{item['notion_page_id']}", chunk_id]
            source_metadata = {
                "source": "notion_page_extraction",
                "notion_page_id": item["notion_page_id"],
                "notion_chunk_id": chunk_id,
            }
            for event_data in item.get("events", []):
                existing_event = StartupEvent.objects.filter(
                    organization=organization,
                    canonical_key=event_data["canonical_key"],
                ).first()
                if existing_event is not None:
                    backups_changed = _backup_event_if_needed(run, existing_event, backups) or backups_changed
                evidence_ids = event_data.get("evidence_message_ids", []) or source_record_ids
                StartupEvent.objects.update_or_create(
                    organization=organization,
                    canonical_key=event_data["canonical_key"],
                    defaults={
                        "run": run,
                        "event_type": event_data["event_type"],
                        "title": event_data["title"],
                        "summary": event_data.get("summary", ""),
                        "event_date": event_data.get("event_date"),
                        "month_bucket": event_data["month_bucket"],
                        "date_precision": event_data.get("date_precision"),
                        "sentiment": event_data.get("sentiment", ""),
                        "investor_importance": event_data.get("investor_importance", 3),
                        "quantitative_facts": event_data.get("quantitative_facts", []),
                        "evidence_message_ids": evidence_ids,
                        "evidence_attachment_ids": event_data.get("evidence_attachment_ids", []),
                        "source_thread_ids": event_data.get("source_thread_ids", []) or source_record_ids,
                        "confidence": event_data.get("confidence", 0.0),
                        "status": event_data.get("status", "open"),
                        "needs_review": bool(event_data.get("needs_review", False)),
                        "merge_notes": event_data.get("merge_notes", ""),
                    },
                )
                event_count += 1
            for metric_data in item.get("metrics", []):
                existing_metric = StartupMetricObservation.objects.filter(
                    organization=organization,
                    source_provider=ExternalServiceProvider.NOTION,
                    metric_key=metric_data["metric_key"],
                    period_month=metric_data["period_month"],
                    value_text=metric_data["value_text"],
                ).first()
                if existing_metric is not None:
                    backups_changed = _backup_metric_if_needed(run, existing_metric, backups) or backups_changed
                evidence_ids = metric_data.get("evidence_message_ids", []) or source_record_ids
                StartupMetricObservation.objects.update_or_create(
                    organization=organization,
                    source_thread=None,
                    source_provider=ExternalServiceProvider.NOTION,
                    metric_key=metric_data["metric_key"],
                    period_month=metric_data["period_month"],
                    value_text=metric_data["value_text"],
                    defaults={
                        "run": run,
                        "metric_name": metric_data["metric_name"],
                        "value_number": metric_data.get("value_number"),
                        "unit": metric_data.get("unit", ""),
                        "observed_at": metric_data.get("observed_at"),
                        "confidence": metric_data.get("confidence", 0.0),
                        "evidence_message_ids": evidence_ids,
                        "evidence_attachment_ids": metric_data.get("evidence_attachment_ids", []),
                        "source_record_ids": source_record_ids,
                        "source_metadata": source_metadata,
                        "summary": metric_data.get("summary", ""),
                    },
                )
                metric_count += 1
            if index:
                index.finish_chunk(chunk_id)
            else:
                extracted.add(chunk_id)
        if not index:
            store["extracted_chunk_ids"] = sorted(extracted)
            _save_notion_run_store(connection, run.run_id, store)
        if backups_changed:
            set_startup_update_run_cancel_backups(run, backups)
        run.save(update_fields=["result", "updated_at"])
        return Response(
            {
                "run": _serialize_run(run, request),
                "event_count": event_count,
                "metric_count": metric_count,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateGoogleAnalyticsBackfillView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        run, _organization, _binding, _google_connection, _profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _get_org_and_binding_for_run(run)
        _update_run_step(run, step_key="google_analytics_backfill")
        try:
            result = run_google_analytics_backfill(run)
        except requests.RequestException as exc:
            return Response(
                {
                    "error": "Google Analytics backfill failed while contacting Google Analytics.",
                    "detail": str(exc),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        reports_synced = int(result.get("reports_synced") or 0)
        properties_synced = int(result.get("properties_synced") or 0)
        metrics_synced = int(result.get("metrics_synced") or 0)
        payload = {
            "run": _serialize_run(run, request),
            "provider": "google_analytics",
            "status": result.get("status", "ok"),
            "reports_synced": reports_synced,
            "reportsSynced": reports_synced,
            "properties_synced": properties_synced,
            "propertiesSynced": properties_synced,
            "metrics_synced": metrics_synced,
            "metricsSynced": metrics_synced,
            "properties": result.get("properties", []),
            "has_more": bool(result.get("has_more")),
            "warnings": result.get("warnings", []),
        }
        if result.get("source_unavailable"):
            payload["source_unavailable"] = True
            payload["sourceUnavailable"] = True
            payload["code"] = result.get("code") or "google_analytics_source_unavailable"
            payload["warning"] = result.get("warning") or "Google Analytics is unavailable for this run."
        if result.get("retry_after_seconds") is not None:
            payload["retry_after_seconds"] = result["retry_after_seconds"]
        return Response(payload, status=status.HTTP_200_OK)


class StartupUpdateGoogleAnalyticsClassificationBatchView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]
        run, _organization, _binding, _google_connection, _profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _get_org_and_binding_for_run(run)
        _update_run_step(run, step_key="google_analytics_relevance_classification")
        connection = resolve_google_analytics_connection_for_run(run)
        if connection is None:
            return Response(
                {"run": _serialize_run(run, request), "count": 0, "reports": []},
                status=status.HTTP_200_OK,
            )
        store = get_ga_run_store(connection, run.run_id)
        reports = ga_build_classification_batch(store, limit)
        return Response(
            {"run": _serialize_run(run, request), "count": len(reports), "reports": reports},
            status=status.HTTP_200_OK,
        )


class StartupUpdateGoogleAnalyticsClassificationResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = GoogleAnalyticsClassificationResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        run, _organization, _binding, _google_connection, _profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _get_org_and_binding_for_run(run)
        _update_run_step(run, step_key="google_analytics_relevance_classification")
        connection = resolve_google_analytics_connection_for_run(run)
        if connection is None:
            return Response(
                {"run": _serialize_run(run, request), "updated_count": 0},
                status=status.HTTP_200_OK,
            )
        store = get_ga_run_store(connection, run.run_id)
        updated = ga_apply_classification_results(store, serializer.validated_data["results"])
        save_ga_run_store(connection, run.run_id, store)
        return Response(
            {"run": _serialize_run(run, request), "updated_count": updated},
            status=status.HTTP_200_OK,
        )


class StartupUpdateGoogleAnalyticsExtractionBatchView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def get(self, request, run_id: str):
        serializer = StartupUpdateBatchQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        limit = serializer.validated_data["limit"]
        run, _organization, _binding, _google_connection, _profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _get_org_and_binding_for_run(run)
        _update_run_step(run, step_key="google_analytics_event_extraction")
        connection = resolve_google_analytics_connection_for_run(run)
        if connection is None:
            return Response(
                {"run": _serialize_run(run, request), "count": 0, "reports": []},
                status=status.HTTP_200_OK,
            )
        store = get_ga_run_store(connection, run.run_id)
        reports = ga_build_extraction_batch(
            store,
            limit,
            extractable_labels={str(label) for label in EXTRACTABLE_RELEVANCE_LABELS},
        )
        return Response(
            {"run": _serialize_run(run, request), "count": len(reports), "reports": reports},
            status=status.HTTP_200_OK,
        )


class StartupUpdateGoogleAnalyticsExtractionResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_slack_authority_guarded
    @transaction.atomic
    def post(self, request, run_id: str):
        serializer = GoogleAnalyticsExtractionResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        run, organization, binding, google_connection, profile = (
            _locked_pipeline_run_context(run_id, request=request)
        )
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="google_analytics_event_extraction")
        connection = resolve_google_analytics_connection_for_run(run)
        if connection is None:
            return Response(
                {"run": _serialize_run(run, request), "event_count": 0, "metric_count": 0},
                status=status.HTTP_200_OK,
            )
        store = get_ga_run_store(connection, run.run_id)
        reports = store.get("reports") or {}
        extracted = set(store.get("extracted_report_ids") or [])
        backups = get_startup_update_run_cancel_backups(run)
        backups_changed = False
        event_count = 0
        metric_count = 0
        for item in serializer.validated_data["results"]:
            ga_report_id = item["ga_report_id"]
            bundle = reports.get(ga_report_id) or {}
            property_id = str(bundle.get("property_id") or "")
            if property_id:
                source_record_ids = [f"google_analytics:property:{property_id}", ga_report_id]
            else:
                source_record_ids = [ga_report_id]
            source_metadata = {
                "source": "google_analytics_report_extraction",
                "ga_report_id": ga_report_id,
                "property_id": property_id,
                "report_type": bundle.get("report_type", ""),
            }
            for event_data in item.get("events", []):
                existing_event = StartupEvent.objects.filter(
                    organization=organization,
                    canonical_key=event_data["canonical_key"],
                ).first()
                if existing_event is not None:
                    backups_changed = _backup_event_if_needed(run, existing_event, backups) or backups_changed
                evidence_ids = event_data.get("evidence_message_ids", []) or source_record_ids
                StartupEvent.objects.update_or_create(
                    organization=organization,
                    canonical_key=event_data["canonical_key"],
                    defaults={
                        "run": run,
                        "event_type": event_data["event_type"],
                        "title": event_data["title"],
                        "summary": event_data.get("summary", ""),
                        "event_date": event_data.get("event_date"),
                        "month_bucket": event_data["month_bucket"],
                        "date_precision": event_data.get("date_precision"),
                        "sentiment": event_data.get("sentiment", ""),
                        "investor_importance": event_data.get("investor_importance", 3),
                        "quantitative_facts": event_data.get("quantitative_facts", []),
                        "evidence_message_ids": evidence_ids,
                        "evidence_attachment_ids": event_data.get("evidence_attachment_ids", []),
                        "source_thread_ids": event_data.get("source_thread_ids", []) or source_record_ids,
                        "confidence": event_data.get("confidence", 0.0),
                        "status": event_data.get("status", "open"),
                        "needs_review": bool(event_data.get("needs_review", False)),
                        "merge_notes": event_data.get("merge_notes", ""),
                    },
                )
                event_count += 1
            for metric_data in item.get("metrics", []):
                existing_metric = StartupMetricObservation.objects.filter(
                    organization=organization,
                    source_provider=ExternalServiceProvider.GOOGLE_ANALYTICS,
                    metric_key=metric_data["metric_key"],
                    period_month=metric_data["period_month"],
                    value_text=metric_data["value_text"],
                ).first()
                if existing_metric is not None:
                    backups_changed = _backup_metric_if_needed(run, existing_metric, backups) or backups_changed
                evidence_ids = metric_data.get("evidence_message_ids", []) or source_record_ids
                StartupMetricObservation.objects.update_or_create(
                    organization=organization,
                    source_thread=None,
                    source_provider=ExternalServiceProvider.GOOGLE_ANALYTICS,
                    metric_key=metric_data["metric_key"],
                    period_month=metric_data["period_month"],
                    value_text=metric_data["value_text"],
                    defaults={
                        "run": run,
                        "metric_name": metric_data["metric_name"],
                        "value_number": metric_data.get("value_number"),
                        "unit": metric_data.get("unit", ""),
                        "observed_at": metric_data.get("observed_at"),
                        "confidence": metric_data.get("confidence", 0.0),
                        "evidence_message_ids": evidence_ids,
                        "evidence_attachment_ids": metric_data.get("evidence_attachment_ids", []),
                        "source_record_ids": source_record_ids,
                        "source_metadata": source_metadata,
                        "summary": metric_data.get("summary", ""),
                    },
                )
                metric_count += 1
            extracted.add(ga_report_id)
        store["extracted_report_ids"] = sorted(extracted)
        save_ga_run_store(connection, run.run_id, store)
        if backups_changed:
            set_startup_update_run_cancel_backups(run, backups)
            run.save(update_fields=["result", "updated_at"])
        return Response(
            {
                "run": _serialize_run(run, request),
                "event_count": event_count,
                "metric_count": metric_count,
            },
            status=status.HTTP_200_OK,
        )


def _iter_run_result_candidates(run: ContentFactoryRun):
    from startup_updates.curation_upload import candidates as uploaded_candidates, manifest
    selection = manifest(run)
    if selection:
        return uploaded_candidates(run, selection)
    return iter(_legacy_result_candidates(run))


def _run_result_candidates(run: ContentFactoryRun) -> list[dict[str, Any]]:
    return list(_iter_run_result_candidates(run))


def _legacy_result_candidates(run: ContentFactoryRun) -> list[dict[str, Any]]:
    result = run.result if isinstance(run.result, dict) else {}
    candidates = result.get("update_candidates")
    if isinstance(candidates, list):
        return [item for item in candidates if isinstance(item, dict)]
    founder_review = result.get("founder_review") if isinstance(result.get("founder_review"), dict) else {}
    candidates = founder_review.get("candidates")
    if isinstance(candidates, list):
        return [item for item in candidates if isinstance(item, dict)]
    curation = result.get("curation") if isinstance(result.get("curation"), dict) else {}
    backend_response = curation.get("backend_response") if isinstance(curation.get("backend_response"), dict) else {}
    candidates = backend_response.get("candidates") or backend_response.get("update_candidates")
    if isinstance(candidates, list):
        return [item for item in candidates if isinstance(item, dict)]
    return []


def _save_run_result_candidates(run: ContentFactoryRun, candidates: list[dict[str, Any]] | dict) -> None:
    result = dict(run.result or {})
    result["update_candidates"] = candidates
    run.result = result
    run.save(update_fields=["result", "updated_at"])


class StartupUpdateCurationContextView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def get(self, request, run_id: str):
        try:
            run, organization, binding, google_connection, profile = (
                _locked_pipeline_run_context(run_id, request=request)
            )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="candidate_curation")
        current_month = get_startup_update_run_target_month(run)
        from startup_updates.curation_context import prior_update_context
        prior_updates = []
        if (run.run_request or {}).get("update_date"):
            from startup_updates.update_identity import previous_publications
            for draft, memo, _ in previous_publications(organization, run.run_request["update_id"], date.fromisoformat(run.run_request["update_date"]))[:6]:
                prior_updates.append(prior_update_context(draft, published=True))
        else:
            draft_queryset = organization.monthly_update_drafts.monthly_slots().order_by("-month", "-updated_at")
            if current_month is not None:
                draft_queryset = draft_queryset.filter(month__lt=current_month)
            prior_updates = [prior_update_context(draft) for draft in draft_queryset[:6]]
        input_view = getattr(request, "headers", {}).get("X-Pulse-Input-View")
        paged = input_view == "timeline-pages-v1"
        projected = paged or input_view == "curation-v1"
        if paged:
            from startup_updates.execution import validate_execution
            validate_execution(run, request.headers.get("X-Pulse-Execution-Token"), required=True)
        return Response(
            {
                **({} if projected else {"run": _serialize_run(run, request)}),
                "timeline": None if paged else build_timeline_payload(organization=organization, requested_months=(run.run_request or {}).get("draft_months"), run=run, curation=projected),
                "startup_context": (run.run_request or {}).get("startup_context") or {},
                "external_context": (run.run_request or {}).get("external_context") or {},
                "startup_memory": (run.run_request or {}).get("startup_memory") or {},
                "prior_updates": prior_updates,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateCurationResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def post(self, request, run_id: str):
        if request.headers.get("X-Pulse-Curation-Upload") == "v1":
            from startup_updates.curation_upload import upload
            return upload(request, run_id)
        serializer = CurationResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            run, _organization, _binding, _google_connection, _profile = (
                _locked_pipeline_run_context(run_id, request=request)
            )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="candidate_curation")
        candidates = list(serializer.validated_data["candidates"])
        _save_run_result_candidates(run, candidates)
        if request.headers.get("X-Pulse-Result-Response") == "ack":
            return Response({"candidate_count": len(candidates)})
        return Response(
            {
                "run": _serialize_run(run, request),
                "candidate_count": len(candidates),
                "candidates": candidates,
                "update_candidates": candidates,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateReviewCandidatesView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def get(self, request, run_id: str):
        try:
            run, _organization, _binding, _google_connection, _profile = (
                _locked_pipeline_run_context(run_id, request=request)
            )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        return Response(
            {
                "run": _serialize_run(run, request),
                "candidates": _run_result_candidates(run),
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateFounderReviewAutoApproveView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def post(self, request, run_id: str):
        try:
            run, _organization, _binding, _google_connection, _profile = (
                _locked_pipeline_run_context(run_id, request=request)
            )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="founder_review")
        from startup_updates.curation_upload import BUCKETS, manifest, reviewed as review_candidate
        selection = manifest(run)
        if selection:
            counts = selection["buckets"]
            _save_run_result_candidates(run, {**selection, "reviewed": True})
        else:
            reviewed = []
            counts = dict.fromkeys(BUCKETS, 0)
            for candidate in _legacy_result_candidates(run):
                item, bucket = review_candidate(candidate)
                counts[bucket] += 1
                reviewed.append(item)
            _save_run_result_candidates(run, reviewed)
        outcome = {f"{key}_count": value for key, value in counts.items()}
        if request.headers.get("X-Pulse-Result-Response") == "ack":
            return Response(outcome)
        return Response(
            {
                "run": _serialize_run(run, request),
                **outcome,
                "candidates": _run_result_candidates(run) if selection else reviewed,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateCuratedTimelineView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def get(self, request, run_id: str):
        try:
            run, organization, binding, google_connection, profile = (
                _locked_pipeline_run_context(run_id, request=request)
            )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        audience = str(request.query_params.get("audience") or "investor").strip().lower()
        if audience not in {"investor", "community"}:
            return Response({"error": "audience must be investor or community."}, status=status.HTTP_400_BAD_REQUEST)
        candidate_count = 0
        approved_event_ids = set()
        approved_metric_ids = set()
        for candidate in _iter_run_result_candidates(run):
            candidate_count += 1
            audiences = set(candidate.get("target_audiences") or [])
            founder_status = str(candidate.get("founder_status") or "").lower()
            if founder_status not in {"approved", "auto_approved"}:
                continue
            if audience not in audiences and "both" not in audiences:
                continue
            if candidate.get("event_id"):
                approved_event_ids.add(int(candidate["event_id"]))
            if candidate.get("metric_id"):
                approved_metric_ids.add(int(candidate["metric_id"]))
        timeline = build_timeline_payload(organization=organization, requested_months=(run.run_request or {}).get("draft_months"), run=run)
        for bucket in (timeline.get("months") or {}).values():
            if not isinstance(bucket, dict):
                continue
            bucket["events"] = [
                event for event in bucket.get("events", []) if int(event.get("id") or 0) in approved_event_ids
            ]
            bucket["metrics"] = [
                metric for metric in bucket.get("metrics", []) if int(metric.get("id") or 0) in approved_metric_ids
            ]
        return Response(
            {
                **({} if request.headers.get("X-Pulse-Input-View") == "curation-v1" else {"run": _serialize_run(run, request)}),
                "audience": audience,
                "timeline": timeline,
                "candidate_count": candidate_count,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateTimelineView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def get(self, request, run_id: str):
        try:
            run, organization, binding, google_connection, profile = (
                _locked_pipeline_run_context(run_id, request=request)
            )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        _update_run_step(run, step_key="timeline_merge")
        return Response(
            {
                **({} if request.headers.get("X-Pulse-Input-View") == "curation-v1" else {"run": _serialize_run(run, request)}),
                "timeline": build_timeline_payload(organization=organization, requested_months=(run.run_request or {}).get("draft_months"), run=run),
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateDraftResultsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def get(self, request, run_id: str):
        try:
            run, organization, _binding, _google_connection, _profile = (
                _locked_pipeline_run_context(run_id, request=request)
            )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        require_month_source_contract(run.run_request or {})
        if request.query_params.get("receipt_version") == "3":
            return self._read_committed_receipts(request, run, organization)
        drafts = list(run.monthly_update_drafts.order_by("-month", "-updated_at"))
        payload = _serialize_draft_results_bundle(drafts)
        if payload is None:
            return Response(
                {"error": "Draft results are not available yet."},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(
            {
                "run_id": run.run_id,
                **payload,
            },
            status=status.HTTP_200_OK,
        )

    def _read_committed_receipts(self, request, run, organization):
        from rest_framework.fields import IntegerField
        from startup_updates.execution import validate_execution
        from startup_updates.revisions import saved_revision_reference, worker_revision_payload
        from startup_updates.worker_receipts import committed_draft_revisions

        validate_execution(run, request.headers.get("X-Pulse-Execution-Token"), required=True)
        raw_revision_id = request.query_params.get("revision_id")
        revision_id = (
            IntegerField(min_value=1, max_value=2**63 - 1).run_validation(raw_revision_id)
            if raw_revision_id is not None else None
        )
        pairs = committed_draft_revisions(run, organization, revision_id=revision_id)
        if revision_id is None:
            return Response({"drafts": [saved_revision_reference(revision) for _, revision in pairs]})

        [(draft, revision)] = pairs
        if request.query_params.get("evidence_transport") == "pages_v1":
            from startup_updates.evidence_pages import paged_review_header
            header = paged_review_header(run, draft, revision)
            if header is not None:
                return Response({"drafts": [header]})
        require_month_source_contract(run.run_request or {}, snapshot=revision.snapshot)
        return Response({"drafts": [{
            **_serialize_draft(draft, include_revision=False),
            "structured_memo": revision.structured_memo,
            "rendered_markdown": revision.rendered_markdown,
            **worker_revision_payload(revision, version=2),
        }]})

    @transaction.atomic
    def post(self, request, run_id: str):
        try:
            run, organization, binding, google_connection, profile = (
                _locked_pipeline_run_context(run_id, request=request)
            )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled_response = _reject_if_run_cancelled(run)
        if cancelled_response is not None:
            return cancelled_response
        require_month_source_contract(run.run_request or {})
        serializer = DraftResultsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        from rest_framework.exceptions import ValidationError
        from startup_updates.revisions import RevisionConflict
        months = [item["month"].isoformat() for item in serializer.validated_data["drafts"]]
        if not months or len(set(months)) != len(months) or set(months) != set((run.run_request or {}).get("draft_months", [])):
            raise ValidationError({"drafts": "Provide exactly one draft for every requested reporting period."})
        receipt_version = request.headers.get("X-Pulse-Receipt-Version", "1")
        if receipt_version not in {"1", "2", "3"}:
            raise ValidationError({"receiptVersion": "Unsupported worker receipt version."})
        if receipt_version == "3":
            from startup_updates.execution import validate_execution

            validate_execution(run, request.headers.get("X-Pulse-Execution-Token"), required=True)
            if run.status not in {ContentFactoryRunStatus.QUEUED, ContentFactoryRunStatus.RUNNING}:
                raise RevisionConflict("This run is no longer accepting draft results.")
            review_write = any(
                item.get("revision_id") or item.get("repair_revision_id") for item in serializer.validated_data["drafts"]
            )
            if review_write and run.current_step != "groundedness_review":
                raise RevisionConflict("Acknowledge the saved draft before submitting its review.")
        if receipt_version != "3" or run.current_step != "groundedness_review":
            _update_run_step(run, step_key="draft_generation")

        replace_existing = bool((run.run_request or {}).get("force_regenerate"))
        backups = get_startup_update_run_cancel_backups(run)
        backups_changed = False
        saved = []
        try:
            for item in serializer.validated_data["drafts"]:
                from startup_updates.update_identity import run_update
                existing_draft = run_update(run, item["month"])
                if existing_draft is not None:
                    backups_changed = _backup_draft_if_needed(run, existing_draft, backups) or backups_changed
                from startup_updates.revisions import save_revision
                from startup_updates.models import MonthlyEvidenceSnapshot, MonthlyUpdateRevision
                pin = (run.run_request or {}).get("evidence_snapshots", {}).get(item["month"].isoformat())
                if not pin or pin["snapshot_id"] != item["snapshot_id"]:
                    raise RevisionConflict("Capture this run's evidence before generation.")
                snapshot = get_object_or_404(MonthlyEvidenceSnapshot, pk=item["snapshot_id"], organization=organization)
                require_month_source_contract(run.run_request or {}, snapshot=snapshot)
                Organization.objects.select_for_update().get(pk=organization.pk)
                draft = run_update(run, item["month"], create=True)
                draft = MonthlyUpdateDraft.objects.select_for_update().get(pk=draft.pk)
                if item.get("revision_id"):
                    revision = draft.current_revision
                    if not revision or revision.pk != item["revision_id"] or revision.content_hash != item.get("revision_hash") or revision.snapshot_id != snapshot.pk or revision.audience != item["audience"]:
                        raise RevisionConflict()
                    if receipt_version == "3" and (
                        (run.run_request or {}).get("saved_revisions", {}).get(item["month"].isoformat(), {}).get("revision_id") != revision.pk
                        or draft.run_id != run.pk
                    ):
                        raise RevisionConflict("Review must match the revision committed by this run.")
                    validation = {"groundedness_status": item["groundedness_status"], "notes": item.get("groundedness_notes", ""), "run_id": run.run_id}
                    # Validation metadata can be attached; the reviewed content stays immutable.
                    MonthlyUpdateRevision.objects.filter(pk=revision.pk).update(validation=validation)
                    draft.groundedness_status = item["groundedness_status"]
                    draft.save(update_fields=["groundedness_status", "updated_at"])
                else:
                    if item.get("expected_revision") != pin["expected_revision"]:
                        raise RevisionConflict("Generation base revision does not match this run.")
                    from startup_updates.cover_images import generated_cover_image
                    memo = generated_cover_image(item["structured_memo"], run.run_request)
                    from startup_updates.financial_history import generated_history_selection
                    memo = generated_history_selection(memo, run.run_request)
                    from startup_updates.overview import founder_overview
                    previous_memo = draft.current_revision.structured_memo if draft.current_revision_id else draft.structured_memo
                    before_overview = memo
                    memo = founder_overview(memo, run.run_request, previous_memo)
                    from startup_updates.evidence_contract import FinancialNarrativeError, content_hash, validate_generated_metric_claims
                    try:
                        validate_generated_metric_claims(memo, snapshot.payload.get("metrics"))
                    except FinancialNarrativeError as exc:
                        # The worker may rewrite its own prose. A founder-pinned
                        # introduction requires a founder decision.
                        pinned = memo is not before_overview and ["startupOverview"] in exc.paths
                        error = ValidationError({
                            "code": "PULSE_FOUNDER_FINANCIAL_NARRATIVE" if pinned else "PULSE_DRAFT_FINANCIAL_NARRATIVE",
                            "detail": str(exc),
                            "month": item["month"].isoformat(),
                        })
                        # DRF otherwise converts numeric list indexes into strings.
                        error.detail["paths"] = exc.paths
                        raise error from exc
                    # A generation retry may only acknowledge the exact same output.
                    prior = (run.run_request or {}).get("saved_revisions", {}).get(item["month"].isoformat())
                    repair_id = item.get("repair_revision_id")
                    if repair_id and prior and prior["input_hash"] != content_hash(memo):
                        if draft.current_revision_id != repair_id or prior["revision_id"] != repair_id or int(prior.get("repair_count", 0)) >= 2:
                            raise RevisionConflict("This revision cannot accept another automatic repair.")
                        if draft.current_revision.validation.get("groundedness_status") not in {"failed", "needs_review"}:
                            raise RevisionConflict("Only an independently reviewed generated revision can be repaired.")
                        revision = save_revision(draft, memo, snapshot=snapshot, audience=draft.current_revision.audience,
                            expected_revision=repair_id, validation={"groundedness_status": "pending", "run_id": run.run_id})
                        current_request = dict(run.run_request or {})
                        current_request.setdefault("saved_revisions", {})[item["month"].isoformat()] = {
                            "revision_id": revision.pk, "input_hash": content_hash(memo), "repair_count": int(prior.get("repair_count", 0)) + 1}
                        run.run_request = current_request
                        run.save(update_fields=["run_request", "updated_at"])
                    elif prior:
                        if draft.current_revision_id != prior["revision_id"] or prior["input_hash"] != content_hash(memo):
                            raise RevisionConflict()
                        revision = draft.current_revision
                    else:
                        requested_audience = (run.run_request or {}).get("audience_visibility", ["just_me"])
                        audience = "public" if requested_audience == ["public"] else "community" if requested_audience == ["community"] else "private"
                        revision = save_revision(draft, memo, snapshot=snapshot, audience=audience, expected_revision=item.get("expected_revision"))
                        MonthlyUpdateRevision.objects.filter(pk=revision.pk).update(validation={"groundedness_status": "pending", "run_id": run.run_id})
                        run_request = dict(run.run_request or {})
                        from startup_updates.evidence_contract import content_hash
                        run_request.setdefault("saved_revisions", {})[item["month"].isoformat()] = {"revision_id": revision.pk, "input_hash": content_hash(memo)}
                        run.run_request = run_request
                        run.save(update_fields=["run_request", "updated_at"])
                    draft.run = run
                    draft.model_name = item.get("model_name", "")
                    draft.save(update_fields=["run", "model_name", "updated_at"])
                if receipt_version == "3":
                    from startup_updates.revisions import saved_revision_reference
                    saved.append(saved_revision_reference(revision))
                else:
                    draft.refresh_from_db()
                    from startup_updates.revisions import worker_revision_payload
                    value = _serialize_draft(draft)
                    value.update(worker_revision_payload(draft.current_revision, version=int(receipt_version)))
                    saved.append(value)

            if backups_changed:
                set_startup_update_run_cancel_backups(run, backups)
                run.save(update_fields=["result", "updated_at"])
        except OperationalError as exc:
            if not _is_transient_sqlite_lock(exc):
                raise
            transaction.set_rollback(True)
            return Response(
                {
                    "error": "transient_database_lock",
                    "detail": "Draft results could not be saved because the database is temporarily locked.",
                    "retryable": True,
                    "retry_after_seconds": settings.SQLITE_LOCK_RETRY_AFTER_SECONDS,
                    "run_id": run.run_id,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if receipt_version == "3":
            return Response({"drafts": saved})

        return Response(
            {
                "run": _serialize_run(run, request),
                "drafts": saved,
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateDraftListView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        domain = normalize_domain(request.query_params.get("domain") or "")
        if not domain:
            return Response(
                {"error": "domain query parameter is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization = get_object_or_404(Organization, domain=domain)
        if "dispatch_month" in request.query_params:
            from startup_updates.ops_recovery import recoverable_runs

            raw_month = request.query_params["dispatch_month"]
            try:
                month = date.fromisoformat(raw_month)
                if month.day != 1 or month.isoformat() != raw_month:
                    raise ValueError
            except ValueError:
                return Response({"detail": "dispatch_month must be YYYY-MM-01."}, status=400)
            return Response({
                "domain": organization.domain,
                "has_draft": organization.monthly_update_drafts.filter(month=month).exists(),
                "has_open_run": recoverable_runs().filter(domain=organization.domain).exists(),
            })
        drafts = organization.monthly_update_drafts.order_by("-month", "-updated_at")
        return Response(
            {
                "domain": organization.domain,
                "drafts": [_serialize_draft(draft) for draft in drafts],
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateDraftDetailView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request, draft_id: int):
        draft = get_object_or_404(MonthlyUpdateDraft.objects.select_related("organization"), pk=draft_id)
        events = list(
            StartupEvent.objects.filter(
                organization=draft.organization,
                id__in=list(draft.evidence_event_ids or []),
            ).order_by("month_bucket", "-investor_importance", "title")
        )
        metrics = list(
            StartupMetricObservation.objects.filter(
                organization=draft.organization,
                id__in=list(draft.evidence_metric_ids or []),
            ).order_by("period_month", "metric_key")
        )
        return Response(
            {
                "draft": _serialize_draft(draft),
                "events": [_serialize_event(event) for event in events],
                "metrics": [_serialize_metric(metric) for metric in metrics],
            },
            status=status.HTTP_200_OK,
        )


class StartupUpdateOpenRunsView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        raw_limit = request.query_params.get("limit") or 100
        try:
            limit = max(1, min(int(raw_limit), 200))
        except (TypeError, ValueError):
            limit = 100

        from django.db.models import Q
        try:
            after = max(0, int(request.query_params.get("after_id", 0)))
        except (TypeError, ValueError):
            return Response({"detail": "Invalid recovery cursor."}, status=400)
        # Held runs wait behind another month and are released by the backend,
        # never by Valley's recovery. The marker is removed on release.
        rows = (ContentFactoryRun.objects.filter(workflow=STARTUP_UPDATE_WORKFLOW, id__gt=after)
                .exclude(run_request__has_key="pulse_queue").order_by("id"))
        if request.query_params.get("view") == "heartbeat":
            return self._heartbeat_page(rows, min(limit, 50))

        if request.query_params.get("view") == "dead_letters":
            from startup_updates.ops_recovery import dead_letter_page, recoverable_runs

            return Response(dead_letter_page(recoverable_runs().filter(id__gt=after).order_by("id"), min(limit, 50)))

        rows = list(rows.filter(
            Q(status__in=list(OPEN_RUN_STATUSES)) | Q(status="failed", resume_available=True),
        )[:limit + 1])
        runs = rows[:limit]
        return Response({"count": len(runs), "runs": [_serialize_open_run(run) for run in runs],
            "next_cursor": runs[-1].pk if len(rows) > limit else None})

    @staticmethod
    def _heartbeat_page(rows, limit):
        from django.db.models.fields.json import KeyTextTransform, KeyTransform
        from django.db.models.functions import Substr

        # Extract just the recovery deadlines in SQL. A stale-run scan should
        # never deserialize or return the entire evidence-bearing result.
        rows = list(rows.filter(status__in=["running", "queued"]).values(
            "id", "run_id", "workflow", "status", "current_step", "updated_at",
            heartbeat_at=Substr(KeyTextTransform("last_heartbeat_at", KeyTransform("_valley_meta", "result")), 1, 64),
            retry_at=Substr(KeyTextTransform("preflight_retry_at", "result"), 1, 64),
        )[:limit + 1])
        runs = []
        for row in rows[:limit]:
            run = {key: row[key] for key in ("run_id", "workflow", "status", "current_step", "updated_at")}
            run["result"] = {
                "_valley_meta": {"last_heartbeat_at": row["heartbeat_at"]},
                "preflight_retry_at": row["retry_at"],
            }
            runs.append(run)
        return Response({
            "count": len(runs),
            "runs": runs,
            "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None,
        })


class StartupUpdateDeadLetterRecoveryView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def post(self, request, run_id):
        from startup_updates.ops_recovery import admit_dead_letter

        if isinstance(request.data, dict) and set(request.data) == {"delivery_token"}:
            token = request.data["delivery_token"]
            if not isinstance(token, str) or len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
                return Response({"detail": "Invalid delivery token."}, status=400)
            return Response(admit_dead_letter(run_id, None, _get_org_and_binding_for_run, delivered=token))

        limit = request.data.get("max_replays") if isinstance(request.data, dict) else None
        if type(limit) is not int or not 1 <= limit <= 2**31 - 1:
            return Response({"detail": "A positive max_replays integer is required."}, status=400)
        return Response(admit_dead_letter(run_id, limit, _get_org_and_binding_for_run))


class MonthlyDispatchTargetsView(APIView):
    """The companies that have opted in to automated monthly investor updates.

    Replaces the ops-managed ``MONTHLY_DISPATCH_BINDINGS`` env allowlist on the
    valley droplet as the source of truth for the monthly scheduler. Each target
    is a ``UserStartupBinding`` with ``monthly_updates_enabled=True`` whose
    organization has a domain — a founder self-serves scheduling per company by
    toggling the flag in-app, and a newly added startup is picked up on the next
    cycle without anyone editing server config.

    Service-key authenticated (valley uses the shared key). The shape mirrors an
    env binding (``user_id`` + ``domain``) plus ``organization_id`` /
    ``binding_id`` so valley can dedupe by the tenant key.
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        bindings = (
            UserStartupBinding.objects.select_related("organization")
            .filter(monthly_updates_enabled=True)
            .exclude(organization__domain__isnull=True)
            .exclude(organization__domain="")
            .order_by("organization__domain", "user_id")
        )
        from founder_tools.membership import has_membership, shared_workspace

        seen = set()
        eligible = []
        for binding in bindings.select_related("user"):
            workspace = shared_workspace(binding.organization)
            if workspace:
                if binding.organization_id in seen or not has_membership(binding.user, workspace):
                    continue
                seen.add(binding.organization_id)
            eligible.append(binding)
        targets = [
            {
                "user_id": binding.user_id,
                "domain": binding.organization.domain,
                "organization_id": binding.organization_id,
                "binding_id": binding.id,
            }
            for binding in eligible
        ]
        return Response({"count": len(targets), "targets": targets}, status=status.HTTP_200_OK)


class StartupUpdateEvidenceSnapshotView(APIView):
    """Pin generation inputs once per run. Retries receive identical evidence."""
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def post(self, request, run_id):
        from startup_updates.revisions import capture_snapshot
        from startup_updates.models import MonthlyEvidenceSnapshot
        queued = (getattr(request, "headers", {}).get("X-Pulse-Capture-Mode") == "queued-v1"
                  and request.headers.get("X-Pulse-Snapshot-View") == "generation-v2")
        if queued:
            from functools import partial
            from startup_updates.work_units import projected_run_authority
            load = partial(projected_run_authority, monthly=True)
            run, organization, *_ = _locked_pipeline_run_context(run_id, request=request, load=load)
        else:
            run, organization, *_ = _locked_pipeline_run_context(run_id, request=request)
        cancelled = _reject_if_run_cancelled(run)
        if cancelled is not None:
            return cancelled
        projection = getattr(request, "headers", {}).get("X-Pulse-Snapshot-View")
        writer_view = projection in {"generation-v1", "generation-v2"}
        if writer_view:
            from startup_updates.execution import validate_execution
            validate_execution(run, request.headers.get("X-Pulse-Execution-Token"), required=True)
        run_request = dict(run.run_request or {})
        require_month_source_contract(run_request)
        pinned = run_request.get("evidence_snapshots")
        if pinned is None and queued:
            from startup_updates.snapshot_queue import enqueue_response
            return enqueue_response(run)
        if pinned is None:
            if "source_evidence_refresh" in (run.step_order or []) and not run_request.get("source_evidence_refreshed"):
                return Response({"error": "Refresh source evidence before capturing the reporting snapshot."}, status=409)
            from startup_updates import receipt_rows
            if (any(receipt.get("output") is None for receipt in (run.result or {}).get("source_evidence", {}).values())
                    or (receipt_rows.enabled(run) and receipt_rows.has_pending_receipts(run))):
                return Response({"error": "Complete staged source extraction before capturing the reporting snapshot."}, status=409)
            pinned = {}
            for raw_month in run_request.get("draft_months", []):
                month = date.fromisoformat(raw_month)
                snapshot = capture_snapshot(organization, month, run=run)
                from startup_updates.update_identity import run_update
                draft = run_update(run, month)
                if run_request.get("update_id") and (draft.current_revision_id if draft else None) != run_request.get("base_revision"):
                    from startup_updates.revisions import RevisionConflict
                    raise RevisionConflict("The update changed after generation started.")
                pinned[raw_month] = {"snapshot_id": snapshot.pk, "expected_revision": draft.current_revision_id if draft else None}
            run_request["evidence_snapshots"] = pinned
            run.run_request = run_request
            run.save(update_fields=["run_request", "updated_at"])
        snapshots = {}
        for month, item in pinned.items():
            if writer_view:
                from startup_updates.generation_inputs import generation_inputs
                snapshot = generation_inputs(organization, item["snapshot_id"], page_documents=projection == "generation-v2")
            else:
                snapshot = get_object_or_404(MonthlyEvidenceSnapshot, pk=item["snapshot_id"], organization=organization)
            require_month_source_contract(run_request, snapshot=snapshot)
            if writer_view:
                payload = snapshot.payload
            else:
                from startup_updates.monthly_snapshot_archive import logical_payload
                payload = logical_payload(snapshot)
            snapshots[month] = {**item, "payload": payload}
        return Response({"snapshots": snapshots})


# A tool whose evidence refresh keeps failing is left out after this many tries.
SOURCE_REFRESH_MAX_FAILURES = 3


class StartupUpdateSourceEvidenceRefreshView(APIView):
    """Refresh selected evidence with provider I/O outside database transactions.

    Each request does a bounded amount of provider work and saves its progress,
    so a retry continues where the previous one stopped. A tool that needs
    reconnecting, or keeps failing, is left out of the run with a founder-safe
    warning instead of failing the whole draft.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def _leave_out(self, request, run_id, provider, exc=None):
        """Record a refresh failure; skip the tool once it cannot recover."""
        from startup_updates.preflight import skipped_source_entry, source_failure_check
        check = source_failure_check(provider, exc) if exc is not None else {"provider": provider, "status": "needs_reconnect"}
        with transaction.atomic():
            run, organization, binding, connection, profile = _locked_pipeline_run_context(run_id, request=request)
            cancelled = _reject_if_run_cancelled(run)
            if cancelled is not None:
                return cancelled
            progress = dict((run.result or {}).get("event_source_progress") or {})
            entry = dict(progress.get(provider) or {})
            entry["failures"] = int(entry.get("failures") or 0) + 1
            progress[provider] = entry
            run.result = {**(run.result or {}), "event_source_progress": progress}
            skip = check["status"] == "needs_reconnect" or entry["failures"] >= SOURCE_REFRESH_MAX_FAILURES
            if skip:
                run_request = dict(run.run_request or {})
                run_request["skipped_sources"] = {**(run_request.get("skipped_sources") or {}),
                    provider: skipped_source_entry(check)}
                run.run_request = run_request
            run.save(update_fields=["run_request", "result", "updated_at"])
        if skip:
            return Response({"pending": True, "provider": provider, "skipped": True})
        return Response({"error": "source_refresh_wait", "detail": "MLAI could not read this tool just now. Your progress is saved.",
            "retryable": True, "retry_after_seconds": 15}, status=503)

    def post(self, request, run_id):
        from startup_updates.source_evidence import refresh_manual_documents, EXTRACTION_VERSION
        from startup_updates.preflight import effective_input_sources
        with transaction.atomic():
            run, organization, binding, connection, profile = _locked_pipeline_run_context(run_id, request=request)
            cancelled = _reject_if_run_cancelled(run)
            if cancelled is not None:
                return cancelled
            run_request = dict(run.run_request or {})
            if run_request.get("source_evidence_refreshed"):
                return Response(run_request["source_evidence_refreshed"])
        sources = set(effective_input_sources(run_request, run.result))
        from startup_updates.event_sources import fetch_event_page, commit_event_page
        from startup_updates.bank_sources import fetch_bank_page, commit_bank_page
        progress = (run.result or {}).get("event_source_progress") or {}
        for provider in sorted(sources & {"humanitix", "luma", "bank_feed"}):
            if progress.get(provider, {}).get("complete"):
                continue
            try:
                rows, page = (fetch_bank_page(run, binding, progress.get(provider, {}))
                    if provider == "bank_feed" else fetch_event_page(run, binding, provider, progress.get(provider, {})))
            except Exception as exc:
                logger.warning("Pulse evidence refresh failed", extra={"run_id": run.run_id, "provider": provider}, exc_info=True)
                return self._leave_out(request, run_id, provider, exc)
            with transaction.atomic():
                run, organization, binding, connection, profile = _locked_pipeline_run_context(run_id, request=request)
                if provider == "bank_feed":
                    commit_bank_page(run, rows, page)
                else:
                    commit_event_page(run, provider, rows, page)
                run.save(update_fields=["result", "updated_at"])
            return Response({"pending": True, "provider": provider})
        warnings = refresh_manual_documents(organization, run) if "manual_documents" in sources else []
        stripe_complete = False
        if "stripe" in sources:
            from integrations.services.finance import sync_stripe_connection_page, publish_financial_metric_observations
            connections = ExternalServiceConnection.objects.filter(organization=organization,
                user=binding.user, provider=ExternalServiceProvider.STRIPE).exclude(status=ExternalServiceConnectionStatus.DISCONNECTED)
            pin = (run_request.get("source_connection_pins") or {}).get("stripe")
            if pin:
                connections = connections.filter(pk=pin)
            connections = list(connections)
            if not connections:
                return self._leave_out(request, run_id, "stripe")
            stripe_progress = dict(progress.get("stripe") or {})
            for stripe in connections:
                state = (stripe_progress.get("connections") or {}).get(str(stripe.pk)) or {}
                if state.get("complete"):
                    continue
                try:
                    state = sync_stripe_connection_page(stripe, state)
                except Exception as exc:
                    logger.warning("Pulse Stripe refresh failed", extra={"run_id": run.run_id, "connection_id": stripe.pk}, exc_info=True)
                    return self._leave_out(request, run_id, "stripe", exc)
                with transaction.atomic():
                    run, organization, binding, connection, profile = _locked_pipeline_run_context(run_id, request=request)
                    saved_progress = dict((run.result or {}).get("event_source_progress") or {})
                    saved_stripe = dict(saved_progress.get("stripe") or {})
                    saved_stripe["connections"] = {**(saved_stripe.get("connections") or {}), str(stripe.pk): state}
                    saved_stripe.pop("failures", None)
                    saved_progress["stripe"] = saved_stripe
                    run.result = {**(run.result or {}), "event_source_progress": saved_progress}
                    run.save(update_fields=["result", "updated_at"])
                if not state.get("complete"):
                    return Response({"pending": True, "provider": "stripe"})
            stripe_complete = True
        with transaction.atomic():
            run, organization, binding, connection, profile = _locked_pipeline_run_context(run_id, request=request)
            cancelled = _reject_if_run_cancelled(run)
            if cancelled is not None:
                return cancelled
            current = dict(run.run_request or {})
            if current.get("source_evidence_refreshed"):
                return Response(current["source_evidence_refreshed"])
            receipt = {"version": EXTRACTION_VERSION, "stripe_complete": stripe_complete,
                "warnings": warnings, "completed_at": timezone.now().isoformat()}
            current["source_evidence_refreshed"] = receipt
            current["external_context"] = {**(current.get("external_context") or {}), "source_refresh": receipt}
            run.run_request = current
            if stripe_complete and "xero" not in effective_input_sources(current, run.result):
                publish_financial_metric_observations(organization=organization, run=run)
            run.save(update_fields=["run_request", "updated_at"])
        return Response(receipt)


def _run_accounts_scoped(function):
    @wraps(function)
    def scoped(self, request, run_id, *args, **kwargs):
        from integrations.services.source_accounts import report_account_scope
        run = _get_run_or_404(run_id)
        organization, binding, _google, _profile = _get_org_and_binding_for_run(run)
        with report_account_scope(binding.user, organization, (run.run_request or {}).get("source_connection_pins")):
            return function(self, request, run_id, *args, **kwargs)
    return scoped


class StartupUpdateSourcePreflightView(APIView):
    """Check every selected source and checkpoint bounded discovery before collection.

    With ``skip_unavailable`` (sent by the worker once waiting no longer
    helps), a tool that cannot be read is left out of this run and recorded in
    ``run_request["skipped_sources"]`` with a founder-safe reason, and the
    barrier opens for the rest. The barrier stays closed only when nothing
    usable remains.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @_run_accounts_scoped
    def post(self, request, run_id):
        from startup_updates.preflight import (require_source_preflight, SourcesNotReady, UNSKIPPABLE_SOURCES,
            apply_xero_cooldown, source_failure_check, skip_failed_checks)
        from startup_updates.activity_scope import discover_resource_page
        from startup_updates.services import refresh_startup_update_run_source_context, startup_update_run_financial_window
        run = _get_run_or_404(run_id)
        organization, binding, _google, _profile = _get_org_and_binding_for_run(run)
        if run.status in {"cancelled", "completed"}:
            return Response({"error": "run_cancelled"}, status=409)
        saved = dict(run.run_request or {})
        skip = isinstance(request.data, dict) and request.data.get("skip_unavailable") is True
        skipped = dict(saved.get("skipped_sources") or {})
        def reading():
            return [source for source in saved.get("input_sources") or [] if source not in skipped]
        def summary():
            return list(skipped.values())
        def failed_checks(checks):
            """Keep every failure durable even when a later preparation probe fails."""
            with transaction.atomic():
                locked = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
                from startup_updates.execution import validate_execution
                validate_execution(locked, request.headers.get("X-Pulse-Execution-Token"))
                if locked.status == "cancelled" or locked.run_request != saved:
                    return Response({"error": "run_cancelled"}, status=409)
                locked.run_request = {**(locked.run_request or {}), "source_preflight_complete": False}
                locked.result = {**(locked.result or {}), "source_preflight": {
                    "checks": checks, "ready": False, "checked_at": timezone.now().isoformat()}}
                locked.save(update_fields=["run_request", "result", "updated_at"])
            # After a skip request the barrier closes either because nothing usable
            # is left, or because the founder's own notes or documents are not
            # ready yet (those are never skipped, so the worker waits for them).
            input_not_ready = any(c.get("status") != "ready" and c.get("provider") in UNSKIPPABLE_SOURCES
                and c.get("provider") not in skipped for c in checks)
            return Response({"ready": False, "checks": checks, "skippedSources": summary(),
                "nothingUsable": skip and not input_not_ready, "inputNotReady": input_not_ready})
        def skip_or_fail(checks):
            """Return None to continue with the remaining tools, else the closed barrier."""
            if skip and skip_failed_checks(checks, skipped):
                return None
            return failed_checks(checks)
        # Probes and provider I/O never hold a run/organization transaction.
        from django.utils.dateparse import parse_datetime
        previous = (run.result or {}).get("source_preflight") or {}
        checks = previous.get("checks")
        checked_at = parse_datetime(str(previous.get("checked_at") or ""))
        expired = checked_at is None or checked_at.tzinfo is None or (timezone.now() - checked_at).total_seconds() > 120
        if not checks or expired or any(check.get("status") != "ready" for check in checks if check.get("provider") not in skipped):
            checked_at = timezone.now()
            if not reading():
                return failed_checks(checks or [])
            try:
                checks = require_source_preflight(user=binding.user, organization=organization,
                    input_sources=reading(), manual_document_ids=saved.get("manual_document_ids"),
                    manual_summary=saved.get("manual_summary", ""), connection_pins=saved.get("source_connection_pins"))
            except SourcesNotReady as exc:
                checks = exc.detail["sourceChecks"]
                closed = skip_or_fail(checks)
                if closed is not None:
                    return closed
            # Earlier skipped tools stay listed so the founder sees every result.
            checks = [*checks, *[check for check in previous.get("checks") or []
                if check.get("provider") in skipped and check.get("provider") not in {c.get("provider") for c in checks}]]
        pins = saved.get("source_connection_pins") or {}
        mismatches = {c["provider"] for c in checks if pins.get(c["provider"]) is not None
            and c.get("status") == "ready" and c["provider"] not in skipped
            and str(c.get("connectionId")) != str(pins[c["provider"]])}
        if mismatches:
            checks = [{**c, "status": "needs_reconnect",
                "message": "This account changed. Start again with the intended connection."}
                if c["provider"] in mismatches else c for c in checks]
            closed = skip_or_fail(checks)
            if closed is not None:
                return closed
        discovery = dict((run.result or {}).get("source_discovery") or {})
        if saved.get("automatic_source_scope_requested"):
            for provider in sorted(set(reading()) & {"slack", "linear", "google_analytics"}):
                if not discovery.get(provider, {}).get("complete"):
                    try:
                        discovery[provider] = discover_resource_page(binding.user, organization, provider, discovery.get(provider))
                    except Exception as exc:
                        checks = [{**c, **source_failure_check(provider, exc)}
                            if c["provider"] == provider else c for c in checks]
                        closed = skip_or_fail(checks)
                        if closed is not None:
                            return closed
                        continue
                    break
        complete = not saved.get("automatic_source_scope_requested") or all(discovery.get(p, {}).get("complete") for p in
            set(reading()) & {"slack", "linear", "google_analytics"})
        if complete:
            # All selected connections have passed. Only now perform the
            # existing period-specific financial collection, outside row locks.
            from vibe_raising.views import _sync_selected_connector_sources_for_draft
            automatic = bool(saved.get("automatic_source_scope_requested"))
            warnings = {}
            # Linear is the only preparation branch that raises; it runs on its
            # own so skipping it never drops Xero's warnings from the same pass.
            if "linear" in reading():
                try:
                    warnings.update(_sync_selected_connector_sources_for_draft(binding.user, ["linear"],
                        organization=organization, automatic_scope=automatic))
                except (ConnectorOAuthError, ConnectorRateLimitError, requests.RequestException) as exc:
                    logger.warning("Pulse source preparation failed", extra={"run_id": run.run_id, "provider": "linear"})
                    checks = [{**c, **source_failure_check("linear", exc)}
                        if c["provider"] == "linear" else c for c in checks]
                    closed = skip_or_fail(checks)
                    if closed is not None:
                        return closed
            # Xero returns its failures in the warnings mapping.
            warnings.update(_sync_selected_connector_sources_for_draft(binding.user,
                [source for source in reading() if source != "linear"],
                organization=organization, automatic_scope=automatic))
            if any(warnings.values()):
                checks = apply_xero_cooldown([
                    {**c, "status": "temporarily_unavailable", "message": "This source could not refresh. Check it before continuing."}
                    if warnings.get(c["provider"]) else c for c in checks])
                closed = skip_or_fail(checks)
                if closed is not None:
                    return closed
        with transaction.atomic():
            locked = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
            from startup_updates.execution import validate_execution
            validate_execution(locked, request.headers.get("X-Pulse-Execution-Token"))
            if locked.status == "cancelled" or locked.run_request != saved:
                return Response({"error": "run_cancelled", "detail": "The generation request changed."}, status=409)
            locked.result = {**(locked.result or {}), "source_preflight": {"checks": checks, "ready": False, "checked_at": checked_at.isoformat()}, "source_discovery": discovery}
            current = dict(locked.run_request or {})
            if skipped:
                current["skipped_sources"] = skipped
            if complete:
                if saved.get("automatic_source_scope_requested"):
                    current["automatic_source_scope"] = {p: item["ids"] for p, item in discovery.items() if p not in skipped}
                current["source_preflight_complete"] = False
                current["source_connection_pins"] = {c["provider"]: c.get("connectionId") for c in checks
                    if c.get("connectionId") and c["provider"] not in skipped}
            locked.run_request = current
            locked.save(update_fields=["result", "run_request", "updated_at"])
        if complete:
            # Preserve the established connector -> run lock order. Never take
            # Slack authority locks while already holding the run row lock.
            try:
                windows = startup_update_run_financial_window(saved)
            except (TypeError, ValueError):
                logger.exception("Pulse run has an unreadable reporting month", extra={"run_id": run.run_id})
                return Response({"error": "invalid_reporting_period",
                    "detail": "MLAI could not read this update's month. Start the draft again."}, status=400)
            refresh_startup_update_run_source_context(run=locked, organization=organization,
                input_sources=reading(), start_date=windows["financial_start_date"],
                end_date=windows["financial_end_date"], manual_document_ids=saved.get("manual_document_ids"),
                manual_summary=saved.get("manual_summary", ""),
                execution_token=request.headers.get("X-Pulse-Execution-Token"))
            # A quota can be reached after the lightweight probe, including by
            # another worker. Never open the barrier on partially refreshed data.
            checks = apply_xero_cooldown(checks)
            if skip:
                skip_failed_checks(checks, skipped)
            remaining = [check for check in checks if check.get("provider") not in skipped]
            complete = bool(remaining) and all(check.get("status") == "ready" for check in remaining)
            with transaction.atomic():
                final = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
                validate_execution(final, request.headers.get("X-Pulse-Execution-Token"))
                if final.status == "cancelled":
                    return Response({"error": "run_cancelled"}, status=409)
                final.run_request = {**(final.run_request or {}), "source_preflight_complete": complete,
                    **({"skipped_sources": skipped} if skipped else {})}
                final.result = {**(final.result or {}), "source_preflight": {"checks": checks, "ready": complete, "checked_at": checked_at.isoformat()}}
                final.save(update_fields=["run_request", "result", "updated_at"])
        remaining = [check for check in checks if check.get("provider") not in skipped]
        return Response({"ready": complete, "pending": not complete and bool(remaining) and all(c.get("status") == "ready" for c in remaining),
            "checks": checks, "skippedSources": summary(), "nothingUsable": not remaining,
            "inputNotReady": any(c.get("status") != "ready" and c.get("provider") in UNSKIPPABLE_SOURCES for c in remaining)})


class StartupUpdateExecutionView(APIView):
    """Claim or resume an execution using existing durable run state."""
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def post(self, request, run_id):
        from startup_updates.execution import claim_execution
        from startup_updates.revisions import DRAFT_RECEIPT_VERSION
        from startup_updates.stage_progress import STAGE_PROGRESS_PROTOCOL
        from startup_updates.work_units import MAX_WORK_UNIT_BYTES, WORK_UNITS_PROTOCOL
        from startup_updates.worker_progress import HEARTBEAT_PROTOCOL, PROGRESS_PROTOCOL
        from startup_updates.timeline_pages import supports_timeline_pages

        run = get_object_or_404(ContentFactoryRun.objects.select_for_update(), run_id=run_id, workflow=STARTUP_UPDATE_WORKFLOW)
        organization, binding, _google, _profile = _get_org_and_binding_for_run(run)
        result = claim_execution(run, owner=request.data.get("owner"), resume=request.data.get("resume") is True)
        return Response({
            **result,
            "draft_receipt_version": DRAFT_RECEIPT_VERSION,
            "progress_protocol": PROGRESS_PROTOCOL,
            "stage_progress_protocol": STAGE_PROGRESS_PROTOCOL,
            "heartbeat_protocol": HEARTBEAT_PROTOCOL,
            "max_checkpoint_bytes": settings.DATA_UPLOAD_MAX_MEMORY_SIZE,
            "work_units_protocol": WORK_UNITS_PROTOCOL,
            "curation_upload_protocol": 1,
            "timeline_pages_protocol": int(supports_timeline_pages(run)),
            "snapshot_queue_protocol": 1,
            "review_evidence_pages_protocol": 1,
            "generation_documents_protocol": 1,
            "max_work_unit_bytes": MAX_WORK_UNIT_BYTES,
        })
