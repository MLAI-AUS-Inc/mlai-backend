from __future__ import annotations

from integrations.services.source_accounts import google_connection_for_binding

from integrations.services.slack_source_privacy import slack_source_queryset

from startup_updates.evidence_contract import customer_receipt
from startup_updates.run_projection import RunJSONProjection

import logging
import copy
import re
import uuid
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from typing import Any, Iterable, Optional, Union
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Case, F, JSONField, When
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from integrations import http_client
from organizations.models import Organization
from workflow_runs.models import (
    ContentFactoryApprovalState,
    ContentFactoryRun,
    ContentFactoryRunStatus,
    ContentFactoryRunStep,
    ContentFactoryRunStepAttempt,
    ContentFactoryStepStatus,
)
from integrations.models import (
    ExternalServiceConnection,
    ExternalFinancialRecord,
    ExternalServiceConnectionStatus,
    ExternalServiceProvider,
)
from integrations.services.xero_scopes import (
    XERO_REPORT_SCOPE,
    xero_has_cash_report_scope,
    xero_has_report_scope,
)
from integrations.services.gmail_scopes import (
    GMAIL_RECONNECT_WARNING,
    has_gmail_read_scope,
)
from startup_updates.models import (
    GmailMessageArtifact,
    GmailRelevanceLabel,
    GmailThreadArtifact,
    GoogleAnalyticsPropertySelection,
    LinearIssueArtifact,
    LumaEventSelection,
    LinearProjectArtifact,
    LinearProjectSelection,
    LinearProjectUpdateArtifact,
    SlackChannelSelection,
    SlackThreadArtifact,
    StartupEvent,
    StartupManualDocument,
    StartupMetricObservation,
    MonthlyUpdateDraft,
    MonthlyUpdateDraftStatus,
    GmailSyncCursor,
    StartupProfile,
    UserStartupBinding,
)
from startup_updates.slack_lineage import (
    parse_slack_thread_public_id,
    pin_slack_run_authority,
    slack_run_authority_for_connection,
    slack_run_authority_from_request,
    slack_run_authority_is_present,
)
from integrations.services.valley_harness import ValleyHarnessResult, notify_valley_run_created
from integrations.utils import normalize_domain
from vibe_raising.audience_visibility import (
    default_audience_visibility,
    monthly_update_visibility,
    normalize_audience_visibility,
)


logger = logging.getLogger(__name__)

STARTUP_UPDATE_WORKFLOW = "startup_monthly_update"
DEFAULT_BACKFILL_MONTHS = 1
DEFAULT_CLASSIFICATION_BATCH_SIZE = 40
DEFAULT_ATTACHMENT_BYTES_LIMIT = 10 * 1024 * 1024
DEFAULT_MAX_SOURCE_THREADS = 40
SUPERSEDED_GMAIL_CONNECTION_ERROR = "Superseded by a newer Gmail connection."
MANUAL_DOCUMENTS_SOURCE = "manual_documents"
MAX_MANUAL_DOCUMENT_CONTEXT_CHARS = 40000
MAX_MANUAL_DOCUMENT_CONTEXT_CHARS_PER_DOCUMENT = 12000
LUMA_EVENT_CONTEXT_DAYS = 14
LUMA_EVENT_TIMEZONE = "Australia/Melbourne"
MERGEABLE_DRAFT_LIST_SECTIONS = (
    "financial_performance",
    "highlights",
    "lowlights",
    "operations",
    "learnings",
    "next_30_days",
    "asks",
)
HIGH_SIGNAL_TERMS = [
    "arr",
    "mrr",
    "runway",
    "burn",
    "churn",
    "renewal",
    "expansion",
    "pilot",
    "contract",
    "launch",
    "hiring",
    "hire",
    "board",
    "investor",
    "fundraise",
    "fundraising",
    "term sheet",
    "partnership",
    "outage",
    "incident",
    "revenue",
    "customer",
    "signed",
    "deal",
    "mrr",
    "arr",
    "cash",
    "kpi",
    "risk",
    "compliance",
    "security",
    "run rate",
    "invoice",
    "runway",
    "beta",
    "shipped",
    "release",
]
SLACK_HARD_IRRELEVANT_PATTERNS = [
    "has joined the channel",
    "has left the channel",
    "set the channel topic",
    "set the channel purpose",
    "archived the channel",
    "unpinned a message",
    "pinned a message",
    "daily standup",
    "standup reminder",
    "reminder:",
    "calendar reminder",
    "build passed",
    "build failed",
    "workflow run",
    "pull request opened",
    "pull request closed",
]
SLACK_LOW_SIGNAL_PATTERNS = [
    "thanks",
    "thank you",
    "sounds good",
    "nice",
    "ok",
    "okay",
    "done",
    "cool",
    "+1",
    "approved",
    "merged",
]
SLACK_AUTOMATION_AUTHOR_PATTERNS = [
    "bot",
    "github",
    "linear",
    "jira",
    "notion",
    "calendar",
    "standup",
    "zapier",
]
SLACK_COMPACT_MAX_MESSAGES = 40
SLACK_COMPACT_MAX_CHARS = 6000
GMAIL_COMPACT_MAX_MESSAGES = 24
GMAIL_COMPACT_MAX_CHARS = 12000
LOW_SIGNAL_PATTERNS = [
    "unsubscribe",
    "receipt",
    "invoice",
    "verification code",
    "one-time password",
    "otp",
    "calendar invitation",
    "zoom meeting",
    "google calendar",
    "newsletter",
    "promotion",
    "social",
]
HARD_IRRELEVANT_TEXT_PATTERNS = [
    "magic link",
    "verification code",
    "one-time password",
    "password reset",
    "weekly digest",
    "newsletter",
    "recommended for you",
    "top posts",
    "unsubscribe",
    "invitation",
    "calendar invitation",
    "receipt",
    "payment received",
    "order confirmation",
]
HARD_IRRELEVANT_SENDER_LOCALPARTS = {
    "noreply",
    "no-reply",
    "donotreply",
    "mailer-daemon",
    "notifications",
}
HARD_IRRELEVANT_GMAIL_LABELS = {
    "CATEGORY_PROMOTIONS",
    "CATEGORY_SOCIAL",
    "CATEGORY_FORUMS",
}
HARD_IRRELEVANT_PRECEDENCE_VALUES = {"bulk", "list", "junk"}
OPEN_RUN_STATUSES = {
    ContentFactoryRunStatus.QUEUED,
    ContentFactoryRunStatus.RUNNING,
    ContentFactoryRunStatus.BLOCKED,
    ContentFactoryRunStatus.AWAITING_CONFIRMATION,
    ContentFactoryRunStatus.AWAITING_APPROVAL,
    ContentFactoryRunStatus.AWAITING_DELIVERY_MODE,
    ContentFactoryRunStatus.APPROVAL_REQUIRED,
}
STARTUP_UPDATE_CANCELLABLE_STATUSES = OPEN_RUN_STATUSES | {
    ContentFactoryRunStatus.FAILED,
    ContentFactoryRunStatus.DENIED,
}
RUN_CANCEL_BACKUPS_KEY = "_cancel_backups"
VALLEY_META_KEY = "_valley_meta"
RUN_STEP_ORDER = [
    "profile_resolution",
    "gmail_backfill",
    "relevance_classification",
    "thread_hydration",
    "event_extraction",
    "slack_backfill",
    "slack_relevance_classification",
    "slack_event_extraction",
    "linear_backfill",
    "linear_relevance_classification",
    "linear_event_extraction",
    "notion_backfill",
    "notion_relevance_classification",
    "notion_event_extraction",
    "google_analytics_backfill",
    "google_analytics_relevance_classification",
    "google_analytics_event_extraction",
    "timeline_merge",
    "reconciliation_enrichment",
    "candidate_curation",
    "founder_review",
    "draft_generation",
    "groundedness_review",
]
SOURCE_REPROCESS_STEPS = {
    "timeline_merge",
    "reconciliation_enrichment",
    "candidate_curation",
    "founder_review",
    "draft_generation",
    "groundedness_review",
}
SLACK_CLASSIFICATION_DOWNSTREAM_STEPS = {
    "slack_event_extraction",
    *SOURCE_REPROCESS_STEPS,
}
SLACK_STEP_KEYS = {
    "slack_backfill",
    "slack_relevance_classification",
    "slack_event_extraction",
}
LINEAR_CLASSIFICATION_DOWNSTREAM_STEPS = {
    "linear_event_extraction",
    *SOURCE_REPROCESS_STEPS,
}
LINEAR_STEP_KEYS = {
    "linear_backfill",
    "linear_relevance_classification",
    "linear_event_extraction",
}
NOTION_CLASSIFICATION_DOWNSTREAM_STEPS = {
    "notion_event_extraction",
    *SOURCE_REPROCESS_STEPS,
}
NOTION_STEP_KEYS = {
    "notion_backfill",
    "notion_relevance_classification",
    "notion_event_extraction",
}
GOOGLE_ANALYTICS_CLASSIFICATION_DOWNSTREAM_STEPS = {
    "google_analytics_event_extraction",
    *SOURCE_REPROCESS_STEPS,
}
GOOGLE_ANALYTICS_STEP_KEYS = {
    "google_analytics_backfill",
    "google_analytics_relevance_classification",
    "google_analytics_event_extraction",
}
LINEAR_COMPACT_MAX_ISSUES = 35
LINEAR_COMPACT_MAX_UPDATES = 8
LINEAR_COMPACT_MAX_CHARS = 9000
XERO_REPORTS_SCOPE = XERO_REPORT_SCOPE
XERO_REPORT_METRIC_KEYS = {
    "revenue",
    "netProfitLoss",
    "revenueGrowthRate",
    "burnRate",
    "runway",
    "monthlyCosts",
    "operatingExpenses",
    "costOfSales",
}
XERO_DRAFT_METRIC_KEYS = (
    "revenue",
    "mrr",
    "burnRate",
    "runway",
    "monthlyCosts",
    "invoiceRevenue",
    "cashCollected",
    "revenueGrowthRate",
    "customerCount",
    "invoiceCount",
    "recurringInvoiceCount",
)
XERO_DRAFT_METRIC_LABELS = {
    "revenue": "Revenue",
    "activeUsers": "Active Users",
    "mrr": "MRR",
    "burnRate": "Burn Rate",
    "runway": "Runway",
    "monthlyCosts": "Monthly Costs",
    "operatingExpenses": "Operating Expenses",
    "costOfSales": "Cost of Sales",
    "invoiceRevenue": "Invoice Revenue",
    "cashCollected": "Cash Collected",
    "revenueGrowthRate": "Revenue Growth Rate",
    "customerCount": "Customer Count",
    "churn": "Churn",
    "invoiceCount": "Invoice Count",
    "recurringInvoiceCount": "Recurring Invoice Count",
}

LUMA_DRAFT_METRIC_KEYS = (
    "eventsRun",
    "eventRegistrations",
    "eventAttendees",
    "eventCheckInRate",
)
LUMA_DRAFT_METRIC_LABELS = {
    "eventsRun": "Events Run",
    "eventRegistrations": "Event Registrations",
    "eventAttendees": "Checked-in Attendees",
    "eventCheckInRate": "Check-in Rate",
}


def normalize_startup_update_input_sources(input_sources: Optional[list[str]]) -> list[str]:
    allowed = {
        "gmail",
        ExternalServiceProvider.XERO,
        ExternalServiceProvider.BANK_FEED,
        ExternalServiceProvider.STRIPE,
        ExternalServiceProvider.HUMANITIX,
        ExternalServiceProvider.NOTION,
        ExternalServiceProvider.GOOGLE_DRIVE,
        ExternalServiceProvider.SLACK,
        ExternalServiceProvider.LINEAR,
        ExternalServiceProvider.GOOGLE_ANALYTICS,
        ExternalServiceProvider.LUMA,
        MANUAL_DOCUMENTS_SOURCE,
    }
    if input_sources is None:
        return ["gmail"]
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_source in input_sources:
        source = str(raw_source or "").strip().lower().replace("-", "_")
        if source not in allowed or source in seen:
            continue
        seen.add(source)
        normalized.append(source)
    if any(str(x or "").strip().lower().replace("-", "_") not in allowed for x in input_sources):
        from rest_framework.exceptions import ValidationError
        raise ValidationError({"inputSources": "Choose supported update sources."})
    return normalized


def gmail_required_for_sources(input_sources: Optional[list[str]]) -> bool:
    return "gmail" in normalize_startup_update_input_sources(input_sources)


def merge_source_warnings(
    *warning_groups: Optional[dict[str, list[str]]],
) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {}
    for warning_group in warning_groups:
        if not warning_group:
            continue
        for source, warnings in warning_group.items():
            source_key = str(source or "").strip().lower().replace("-", "_")
            if not source_key:
                continue
            for warning in warnings or []:
                warning_text = str(warning or "").strip()
                if warning_text and warning_text not in merged.setdefault(source_key, []):
                    merged[source_key].append(warning_text)
    return {source: warnings for source, warnings in merged.items() if warnings}


def coerce_startup_update_sources_for_gmail_scope(
    input_sources: Optional[list[str]],
    google_connection=None,
) -> tuple[list[str], object | None, dict[str, list[str]]]:
    selected_input_sources = normalize_startup_update_input_sources(input_sources)
    if "gmail" not in selected_input_sources:
        return selected_input_sources, None, {}
    if google_connection is None or has_gmail_read_scope(google_connection):
        return selected_input_sources, google_connection, {}

    fallback_sources = [source for source in selected_input_sources if source != "gmail"]
    warnings = {"gmail": [GMAIL_RECONNECT_WARNING]}
    if fallback_sources:
        return fallback_sources, None, warnings
    return selected_input_sources, google_connection, warnings


def startup_update_run_input_sources(run: ContentFactoryRun) -> list[str]:
    return normalize_startup_update_input_sources((run.run_request or {}).get("input_sources"))


def startup_update_run_matches_input_sources(
    run: ContentFactoryRun,
    input_sources: Optional[list[str]],
    *,
    google_connection_id: Optional[int],
) -> bool:
    if input_sources is None:
        return True

    requested = set(normalize_startup_update_input_sources(input_sources))
    existing = set(startup_update_run_input_sources(run))
    requested_uses_gmail = "gmail" in requested
    existing_uses_gmail = "gmail" in existing

    if not requested_uses_gmail:
        return not existing_uses_gmail and requested == existing

    if not existing_uses_gmail:
        return False

    run_google_connection_id = get_startup_update_run_google_connection_id(run)
    if google_connection_id is not None and run_google_connection_id not in (None, google_connection_id):
        return False
    return existing.issubset(requested)


def build_startup_update_step_order(input_sources: Optional[list[str]]) -> list[str]:
    selected = set(normalize_startup_update_input_sources(input_sources))
    steps = ["source_preflight", "profile_resolution"]
    if "gmail" in selected:
        steps.extend([
            "gmail_backfill",
            "relevance_classification",
            "thread_hydration",
            "event_extraction",
        ])
    if ExternalServiceProvider.SLACK in selected:
        steps.extend(["slack_backfill", "slack_relevance_classification", "slack_event_extraction"])
    if ExternalServiceProvider.LINEAR in selected:
        steps.extend(["linear_backfill", "linear_relevance_classification", "linear_event_extraction"])
    if ExternalServiceProvider.NOTION in selected:
        steps.extend(["notion_backfill", "notion_relevance_classification", "notion_event_extraction"])
    if ExternalServiceProvider.GOOGLE_ANALYTICS in selected:
        steps.extend([
            "google_analytics_backfill",
            "google_analytics_relevance_classification",
            "google_analytics_event_extraction",
        ])
    steps.extend([
        "source_evidence_refresh",
        "timeline_merge",
        "reconciliation_enrichment",
        "candidate_curation",
        "founder_review",
        "draft_generation",
        "groundedness_review",
    ])
    return steps


def reconcile_startup_update_run_source_steps(
    *,
    run: ContentFactoryRun,
    input_sources: Optional[list[str]],
) -> ContentFactoryRun:
    selected_input_sources = normalize_startup_update_input_sources(input_sources)
    desired_step_order = build_startup_update_step_order(selected_input_sources)
    previous_step_order = list(run.step_order or [])
    previous_steps = set(previous_step_order)
    added_steps = [step for step in desired_step_order if step not in previous_steps]
    slack_was_added = any(step in SLACK_STEP_KEYS for step in added_steps)
    slack_classification_was_added = "slack_relevance_classification" in added_steps
    linear_was_added = any(step in LINEAR_STEP_KEYS for step in added_steps)
    linear_classification_was_added = "linear_relevance_classification" in added_steps
    notion_was_added = any(step in NOTION_STEP_KEYS for step in added_steps)
    notion_classification_was_added = "notion_relevance_classification" in added_steps
    ga_was_added = any(step in GOOGLE_ANALYTICS_STEP_KEYS for step in added_steps)
    ga_classification_was_added = "google_analytics_relevance_classification" in added_steps

    update_fields: list[str] = []
    if previous_step_order != desired_step_order:
        run.step_order = desired_step_order
        update_fields.append("step_order")

    if not run.current_step or run.current_step not in desired_step_order:
        run.current_step = desired_step_order[0]
        update_fields.append("current_step")
    elif "slack_backfill" in added_steps and run.current_step in SOURCE_REPROCESS_STEPS:
        run.current_step = "slack_backfill"
        update_fields.append("current_step")
    elif slack_classification_was_added and run.current_step in SLACK_CLASSIFICATION_DOWNSTREAM_STEPS:
        run.current_step = "slack_relevance_classification"
        update_fields.append("current_step")
    elif "linear_backfill" in added_steps and run.current_step in SOURCE_REPROCESS_STEPS:
        run.current_step = "linear_backfill"
        update_fields.append("current_step")
    elif linear_classification_was_added and run.current_step in LINEAR_CLASSIFICATION_DOWNSTREAM_STEPS:
        run.current_step = "linear_relevance_classification"
        update_fields.append("current_step")
    elif "notion_backfill" in added_steps and run.current_step in SOURCE_REPROCESS_STEPS:
        run.current_step = "notion_backfill"
        update_fields.append("current_step")
    elif notion_classification_was_added and run.current_step in NOTION_CLASSIFICATION_DOWNSTREAM_STEPS:
        run.current_step = "notion_relevance_classification"
        update_fields.append("current_step")
    elif "google_analytics_backfill" in added_steps and run.current_step in SOURCE_REPROCESS_STEPS:
        run.current_step = "google_analytics_backfill"
        update_fields.append("current_step")
    elif ga_classification_was_added and run.current_step in GOOGLE_ANALYTICS_CLASSIFICATION_DOWNSTREAM_STEPS:
        run.current_step = "google_analytics_relevance_classification"
        update_fields.append("current_step")

    if update_fields:
        run.save(update_fields=[*dict.fromkeys(update_fields), "updated_at"])

    existing_steps = {
        step.step_key: step
        for step in ContentFactoryRunStep.objects.filter(run=run)
    }
    for index, step_key in enumerate(desired_step_order):
        step = existing_steps.get(step_key)
        if step is None:
            ContentFactoryRunStep.objects.create(
                run=run,
                step_key=step_key,
                display_order=index,
                required=True,
                status=ContentFactoryStepStatus.PENDING,
            )
            continue
        if step.display_order != index:
            step.display_order = index
            step.save(update_fields=["display_order"])

    if slack_was_added:
        reset_steps = set(SOURCE_REPROCESS_STEPS)
        if slack_classification_was_added:
            reset_steps.update(SLACK_CLASSIFICATION_DOWNSTREAM_STEPS)
        downstream_steps = ContentFactoryRunStep.objects.filter(
            run=run,
            step_key__in=reset_steps,
        )
        ContentFactoryRunStepAttempt.objects.filter(step__in=downstream_steps).delete()
        downstream_steps.update(
            status=ContentFactoryStepStatus.PENDING,
            attempts=0,
            message="",
            started_at=None,
            completed_at=None,
            error="",
            artifacts=[],
        )

    if linear_was_added:
        reset_steps = set(SOURCE_REPROCESS_STEPS)
        if linear_classification_was_added:
            reset_steps.update(LINEAR_CLASSIFICATION_DOWNSTREAM_STEPS)
        downstream_steps = ContentFactoryRunStep.objects.filter(
            run=run,
            step_key__in=reset_steps,
        )
        ContentFactoryRunStepAttempt.objects.filter(step__in=downstream_steps).delete()
        downstream_steps.update(
            status=ContentFactoryStepStatus.PENDING,
            attempts=0,
            message="",
            started_at=None,
            completed_at=None,
            error="",
            artifacts=[],
        )

    if notion_was_added:
        reset_steps = set(SOURCE_REPROCESS_STEPS)
        if notion_classification_was_added:
            reset_steps.update(NOTION_CLASSIFICATION_DOWNSTREAM_STEPS)
        downstream_steps = ContentFactoryRunStep.objects.filter(
            run=run,
            step_key__in=reset_steps,
        )
        ContentFactoryRunStepAttempt.objects.filter(step__in=downstream_steps).delete()
        downstream_steps.update(
            status=ContentFactoryStepStatus.PENDING,
            attempts=0,
            message="",
            started_at=None,
            completed_at=None,
            error="",
            artifacts=[],
        )

    if ga_was_added:
        reset_steps = set(SOURCE_REPROCESS_STEPS)
        if ga_classification_was_added:
            reset_steps.update(GOOGLE_ANALYTICS_CLASSIFICATION_DOWNSTREAM_STEPS)
        downstream_steps = ContentFactoryRunStep.objects.filter(
            run=run,
            step_key__in=reset_steps,
        )
        ContentFactoryRunStepAttempt.objects.filter(step__in=downstream_steps).delete()
        downstream_steps.update(
            status=ContentFactoryStepStatus.PENDING,
            attempts=0,
            message="",
            started_at=None,
            completed_at=None,
            error="",
            artifacts=[],
        )

    return run


def _uniq(values: Iterable[str]) -> list[str]:
    deduped = []
    seen = set()
    for raw in values:
        value = str(raw or "").strip()
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(value)
    return deduped


def _append_note(existing: str, addition: str) -> str:
    existing_text = str(existing or "").strip()
    addition_text = str(addition or "").strip()
    if not addition_text:
        return existing_text
    if not existing_text:
        return addition_text
    if addition_text.lower() in existing_text.lower():
        return existing_text
    return f"{existing_text}\n\n{addition_text}"


def _match_any(values: Iterable[str], haystack: str) -> bool:
    return any(value and value in haystack for value in values)


def _competitor_name_domain_lists(raw_competitors) -> tuple[list[str], list[str]]:
    names = []
    domains = []
    for item in raw_competitors or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            domain = normalize_domain(item.get("domain") or item.get("url") or "")
            if name:
                names.append(name)
            if domain:
                domains.append(domain)
            continue
        text = str(item or "").strip()
        if not text:
            continue
        normalized = normalize_domain(text)
        if "." in normalized and " " not in normalized:
            domains.append(normalized)
        else:
            names.append(text)
    return _uniq(names), _uniq(domains)


def _month_start(value: Optional[Union[date, datetime]] = None) -> date:
    if value is None:
        value = timezone.now().date()
    if isinstance(value, datetime):
        value = value.date()
    return date(value.year, value.month, 1)


def parse_startup_update_target_month(
    value: Optional[Union[str, date, datetime]] = None,
    *,
    reference: Optional[Union[date, datetime]] = None,
) -> date:
    current_month = _month_start(reference)
    if value is None or value == "":
        return current_month
    if isinstance(value, datetime):
        parsed = value.date()
    elif isinstance(value, date):
        parsed = value
    else:
        text = str(value or "").strip()
        try:
            parsed = date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError("target_month must use YYYY-MM-01 format.") from exc
    if parsed.day != 1:
        raise ValueError("target_month must be the first day of a month.")
    target_month = date(parsed.year, parsed.month, 1)
    if target_month > current_month:
        raise ValueError("target_month cannot be in the future.")
    return target_month


DEFAULT_FOUNDER_TIMEZONE = "Australia/Melbourne"
# During the first week of a month a founder is writing up the month just
# finished; afterwards the default is the month in progress.
PREVIOUS_MONTH_DEFAULT_LAST_DAY = 7


def founder_timezone_name(profile=None) -> str:
    """Return the founder's reporting timezone, or MLAI's home timezone.

    ``StartupProfile.reporting_timezone`` defaults to UTC, which in practice
    means "never chosen", so UTC also falls back to Melbourne here. This only
    picks the default month; evidence windows keep the profile's timezone.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    name = str(getattr(profile, "reporting_timezone", "") or "").strip()
    if not name or name == "UTC":
        return DEFAULT_FOUNDER_TIMEZONE
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return DEFAULT_FOUNDER_TIMEZONE
    return name


def default_startup_update_target_month(
    *,
    reference: Optional[datetime] = None,
    timezone_name: Optional[str] = None,
) -> date:
    """Pick the reporting month a founder most likely means right now.

    Days 1 to 7 of a month (in the founder's timezone) default to the previous
    month; later days default to the current month.
    """
    from zoneinfo import ZoneInfo
    now = reference or timezone.now()
    if timezone.is_naive(now):
        now = timezone.make_aware(now, timezone=dt_timezone.utc)
    local_day = now.astimezone(ZoneInfo(timezone_name or DEFAULT_FOUNDER_TIMEZONE)).date()
    month = date(local_day.year, local_day.month, 1)
    if local_day.day <= PREVIOUS_MONTH_DEFAULT_LAST_DAY:
        month = date(month.year - 1, 12, 1) if month.month == 1 else date(month.year, month.month - 1, 1)
    return month


def _aware_utc_datetime(day: date, boundary: time) -> datetime:
    return datetime.combine(day, boundary, tzinfo=dt_timezone.utc)


def build_startup_update_target_windows(
    target_month: Optional[Union[str, date, datetime]] = None,
    *,
    reference: Optional[datetime] = None,
    timezone_name: str = "UTC",
) -> dict[str, Any]:
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(timezone_name)
    now = reference or timezone.now()
    if timezone.is_naive(now):
        now = timezone.make_aware(now, timezone=dt_timezone.utc)
    now = now.astimezone(zone)
    month = parse_startup_update_target_month(target_month, reference=now)
    month_end = _month_end(month)
    narrative_start = datetime.combine(month, time.min, tzinfo=zone)
    narrative_month_end = datetime.combine(month_end, time.max, tzinfo=zone)
    narrative_end = min(now, narrative_month_end)
    financial_start = month
    return {
        "target_month": month,
        "narrative_start": narrative_start,
        "narrative_end": narrative_end,
        "narrative_start_date": narrative_start.date(),
        "narrative_end_date": narrative_end.date(),
        "financial_start_date": financial_start,
        "financial_end_date": narrative_end.date(),
    }


def startup_update_run_financial_window(run_request: dict) -> dict[str, date]:
    """Financial dates for a run's frozen month in its own reporting timezone.

    The run pinned its month and cutoff when it was created, so this never
    compares against "now" in UTC (which rejected the new month for founders
    ahead of UTC during the first hours of a month).
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    request = run_request or {}
    month = date.fromisoformat(str(request.get("target_month") or request.get("current_month")))
    month = date(month.year, month.month, 1)
    try:
        zone = ZoneInfo(request.get("reporting_timezone") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(DEFAULT_FOUNDER_TIMEZONE)
    period = request.get("narrative_period") or {}
    cutoff = parse_datetime(str(period.get("end") or ""))
    if cutoff is not None and cutoff.tzinfo is not None:
        # The narrative period end is exclusive; its last instant is inside.
        end_date = (cutoff - timedelta(microseconds=1)).astimezone(zone).date()
    else:
        end_date = min(_month_end(month), timezone.now().astimezone(zone).date())
    return {"financial_start_date": month, "financial_end_date": max(month, min(end_date, _month_end(month)))}


def get_startup_update_run_target_month(run: ContentFactoryRun) -> Optional[date]:
    return startup_update_request_target_month(run.run_request or {})


def startup_update_request_target_month(run_request: dict) -> Optional[date]:
    raw_value = run_request.get("target_month") or run_request.get("current_month")
    if not raw_value:
        draft_months = run_request.get("draft_months") or []
        if isinstance(draft_months, (list, tuple)) and draft_months:
            raw_value = draft_months[-1]
    if not raw_value:
        return None
    try:
        parsed = date.fromisoformat(str(raw_value))
    except ValueError:
        return None
    if parsed.day != 1:
        return None
    return date(parsed.year, parsed.month, 1)


def startup_update_run_matches_target_month(run: ContentFactoryRun, target_month: date) -> bool:
    return get_startup_update_run_target_month(run) == _month_start(target_month)


def set_startup_update_run_target_month(
    run: ContentFactoryRun,
    target_month: Optional[Union[str, date, datetime]] = None,
    *,
    reference: Optional[datetime] = None,
    window_months: Optional[int] = None,
) -> ContentFactoryRun:
    if (run.run_request or {}).get("update_id"):
        if get_startup_update_run_target_month(run) != _month_start(target_month):
            from startup_updates.revisions import RevisionConflict
            raise RevisionConflict("This run belongs to a different update period.")
        return run
    windows = build_startup_update_target_windows(target_month, reference=reference, timezone_name=(run.run_request or {}).get("reporting_timezone", "UTC"))
    month = windows["target_month"]
    run_request = dict(run.run_request or {})
    if window_months is not None:
        run_request["window_months"] = int(window_months)
    run_request["target_month"] = month.isoformat()
    run_request["current_month"] = month.isoformat()
    run_request["draft_months"] = [month.isoformat()]
    run_request["backfill_window_start"] = windows["narrative_start"].isoformat()
    run_request["backfill_window_end"] = windows["narrative_end"].isoformat()
    from startup_updates.activity_scope import monthly_source_period
    run_request["narrative_period"] = monthly_source_period(month,
        timezone_name=run_request.get("reporting_timezone", "UTC"), as_of=reference or timezone.now())
    run_request["source_period_contract"] = "calendar_month_v1"
    run.run_request = run_request
    run.save(update_fields=["run_request", "updated_at"])
    return run


def iter_recent_month_starts(count: int, *, reference: Optional[Union[date, datetime]] = None) -> list[date]:
    current = _month_start(reference)
    months = []
    for offset in range(count):
        year = current.year
        month = current.month - offset
        while month <= 0:
            month += 12
            year -= 1
        months.append(date(year, month, 1))
    return list(reversed(months))


def build_bank_feed_run_context(*, organization: Organization, start_date: date, end_date: date, connection_id=None) -> dict:
    records = (
        ExternalFinancialRecord.objects.filter(
            organization=organization,
            provider=ExternalServiceProvider.BANK_FEED,
            record_type=ExternalFinancialRecord.RECORD_BANK_TRANSACTION,
            status__iexact="posted",
            transaction_date__gte=start_date,
            transaction_date__lte=end_date,
        )
        .filter(**({"connection_id": connection_id} if connection_id is not None else {}))
        .exclude(connection__status=ExternalServiceConnectionStatus.DISCONNECTED)
        .select_related("financial_account")
        .order_by("-transaction_date", "-posted_at", "-id")
    )
    cash_received = Decimal("0")
    cash_spent = Decimal("0")
    currencies = set()
    notable = []

    for record in records:
        amount = record.amount or Decimal("0")
        if record.currency:
            currencies.add(record.currency)
        is_debit = record.direction.lower() == "debit" or amount < 0
        if is_debit:
            cash_spent += abs(amount)
        else:
            cash_received += abs(amount)
        notable.append(
            {
                "date": record.transaction_date.isoformat() if record.transaction_date else None,
                "description": record.merchant_name or record.description,
                "account": record.financial_account.account_label if record.financial_account else record.external_account_id,
                "amount": str(amount),
                "currency": record.currency,
                "direction": record.direction,
                "category": record.category,
            }
        )

    notable = sorted(
        notable,
        key=lambda item: abs(Decimal(str(item.get("amount") or "0"))),
        reverse=True,
    )[:10]
    return {
        "source": "bank_feed",
        "purpose": "cash_movement_context",
        "warning": "Bank Feed is cash validation context only and should not be used to calculate MRR by default.",
        "period_start": start_date.isoformat(),
        "period_end": end_date.isoformat(),
        "cash_received": str(cash_received),
        "cash_spent": str(cash_spent),
        "transaction_count": records.count(),
        "currencies": sorted(currencies),
        "notable_transactions": notable,
    }


def _monthly_normalized_xero_amount(record: ExternalFinancialRecord) -> Optional[Decimal]:
    amount = record.amount
    if amount is None:
        return None
    payload = record.raw_payload if isinstance(record.raw_payload, dict) else {}
    schedule = payload.get("Schedule") if isinstance(payload.get("Schedule"), dict) else payload.get("schedule")
    schedule = schedule if isinstance(schedule, dict) else {}
    unit = str(schedule.get("Unit") or schedule.get("unit") or "").upper()
    try:
        period = Decimal(str(schedule.get("Period") or schedule.get("period") or "1"))
    except Exception:
        period = Decimal("1")
    if period <= 0:
        period = Decimal("1")
    if unit in {"MONTHLY", "MONTH"}:
        return amount / period
    if unit in {"YEARLY", "YEAR"}:
        return amount / (Decimal("12") * period)
    if unit in {"WEEKLY", "WEEK"}:
        return amount * Decimal("52") / Decimal("12") / period
    if unit in {"DAILY", "DAY"}:
        return amount * Decimal("365") / Decimal("12") / period
    return amount


def _month_end(month: date) -> date:
    next_month = date(month.year + 1, 1, 1) if month.month == 12 else date(month.year, month.month + 1, 1)
    return next_month - timedelta(days=1)


def _xero_schedule(record: ExternalFinancialRecord) -> dict[str, Any]:
    payload = record.raw_payload if isinstance(record.raw_payload, dict) else {}
    schedule = payload.get("Schedule") if isinstance(payload.get("Schedule"), dict) else payload.get("schedule")
    return schedule if isinstance(schedule, dict) else {}


def _xero_schedule_date(record: ExternalFinancialRecord, *keys: str) -> Optional[date]:
    schedule = _xero_schedule(record)
    for key in keys:
        value = schedule.get(key)
        if value is None:
            continue
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        parsed = None
        try:
            from django.utils.dateparse import parse_date

            parsed = parse_date(str(value))
        except Exception:
            parsed = None
        if parsed:
            return parsed
    return None


def _xero_repeating_invoice_active_in_month(record: ExternalFinancialRecord, month: date) -> bool:
    status = str(record.status or "").upper()
    if status in {"DRAFT", "DELETED", "VOIDED"}:
        return False
    month_start = _month_start(month)
    month_end = _month_end(month_start)
    start = _xero_schedule_date(record, "StartDate", "start_date")
    if start is None and record.transaction_date and record.transaction_date <= month_end:
        start = record.transaction_date
    end = _xero_schedule_date(record, "EndDate", "end_date")
    if start and start > month_end:
        return False
    if end and end < month_start:
        return False
    return True


def _report_decimal(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in {"-", "--"}:
        return None
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()")
    text = re.sub(r"[^0-9.\-]", "", text)
    if not text or text in {"-", "."}:
        return None
    try:
        amount = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return -amount if negative and amount > 0 else amount


def _normalize_report_label(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _iter_xero_report_entries(rows: Any, *, section: str = "") -> Iterable[dict[str, Any]]:
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_type = str(row.get("RowType") or row.get("row_type") or "").strip()
        title = str(row.get("Title") or row.get("title") or "").strip()
        cells = row.get("Cells") or row.get("cells") or []
        values = [
            str((cell or {}).get("Value") or (cell or {}).get("value") or "").strip()
            for cell in cells
            if isinstance(cell, dict)
        ]
        label = title or (values[0] if values else "")
        # Standard Xero reports put the requested period in the first value
        # column. Later columns are comparisons, never missing-value fallbacks.
        amount = _report_decimal(values[1]) if len(values) > 1 and row_type.lower() != "header" else None
        if label and amount is not None:
            yield {
                "label": label,
                "normalized_label": _normalize_report_label(label),
                "amount": amount,
                "section": section,
                "normalized_section": _normalize_report_label(section),
                "row_type": row_type,
            }
        nested_rows = row.get("Rows") or row.get("rows")
        child_section = " > ".join(part for part in [section, title] if part)
        yield from _iter_xero_report_entries(nested_rows, section=child_section)


def _xero_report_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    reports = payload.get("Reports") or payload.get("reports") or []
    report = reports[0] if reports and isinstance(reports[0], dict) else {}
    return list(_iter_xero_report_entries(report.get("Rows") or report.get("rows") or []))


def _xero_balance_sheet_date(payload: dict[str, Any]) -> Optional[date]:
    reports = payload.get("Reports") or []
    report = reports[0] if reports and isinstance(reports[0], dict) else {}
    for row in report.get("Rows") or []:
        if str(row.get("RowType", "")).lower() != "header":
            continue
        cells = row.get("Cells") or []
        value = str(cells[1].get("Value") or "").strip() if len(cells) > 1 else ""
        for fmt in ("%d %b %Y", "%d %B %Y", "%d %b %y", "%Y-%m-%d"):
            try:
                return datetime.strptime(value, fmt).date()
            except ValueError:
                continue
    return None


def _xero_report_entry_labels(entries: list[dict[str, Any]]) -> list[str]:
    labels: list[str] = []
    for entry in entries:
        label = str(entry.get("label") or "").strip()
        if label and label not in labels:
            labels.append(label)
    return labels[:40]


def _xero_report_breakdown_rows(
    entries: list[dict[str, Any]],
    *,
    section_terms: tuple[str, ...],
) -> list[dict[str, str]]:
    """Return deterministic, non-total P&L rows suitable for frozen chart data."""
    rows: list[dict[str, str]] = []
    for entry in entries:
        label = str(entry.get("label") or "").strip()
        normalized_label = str(entry.get("normalized_label") or "")
        normalized_section = str(entry.get("normalized_section") or "")
        amount = entry.get("amount")
        if not label or amount is None:
            continue
        if normalized_label.startswith("total ") or normalized_label in {
            "income",
            "revenue",
            "expenses",
            "operating expenses",
            "cost of sales",
            "gross profit",
            "net profit",
            "net loss",
            "net profit/(loss)",
            "net profit / (loss)",
        }:
            continue
        if not any(term in normalized_section for term in section_terms):
            continue
        rows.append(
            {
                "label": label,
                "amount": str(Decimal(str(amount))),
                "section": str(entry.get("section") or ""),
            }
        )
    return rows


def _find_xero_report_amount(entries: list[dict[str, Any]], labels: Iterable[str]) -> Optional[dict[str, Any]]:
    # Match explicit report labels in priority order. Substring matching turns
    # an account such as "Contractor Expenses" into whole-business expenses.
    for label in labels:
        normalized = _normalize_report_label(label)
        for entry in entries:
            if entry["normalized_label"] == normalized:
                return entry
    return None


def _xero_report_amount_entry(entry: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not entry or entry.get("amount") is None:
        return None
    return {
        **entry,
        "amount": entry["amount"],
    }


def _signed_xero_net_amount(entry: dict[str, Any]) -> Decimal:
    amount = Decimal(str(entry.get("amount") or "0"))
    label = _normalize_report_label(entry.get("label"))
    if amount > 0 and "loss" in label and "profit" not in label:
        return -amount
    return amount


def _xero_monthly_cost_entry(
    *,
    cost_of_sales: Optional[dict[str, Any]],
    operating_expenses: Optional[dict[str, Any]],
    total_expenses: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    cost_of_sales = _xero_report_amount_entry(cost_of_sales)
    operating_expenses = _xero_report_amount_entry(operating_expenses)
    total_expenses = _xero_report_amount_entry(total_expenses)
    if cost_of_sales and operating_expenses:
        return {
            "label": "Cost of Sales + Operating Expenses",
            "normalized_label": "cost of sales + operating expenses",
            "amount": cost_of_sales["amount"] + operating_expenses["amount"],
            "section": "",
            "normalized_section": "",
            "row_type": "calculated",
            "component_labels": [cost_of_sales.get("label"), operating_expenses.get("label")],
            "component_amounts": [str(cost_of_sales["amount"]), str(operating_expenses["amount"])],
        }
    return total_expenses or operating_expenses or cost_of_sales


def _xero_revenue_entry(
    income: Optional[dict[str, Any]],
    other_income: Optional[dict[str, Any]],
    net: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Whole-report revenue: trading income plus Other Income (grants, interest).

    A report with a Net Profit row but no income rows has zero revenue, not an
    unknown one: Xero omits empty sections rather than printing a zero total.
    """
    parts = [entry for entry in (income, other_income) if entry]
    if not parts:
        if not net:
            return None
        return {"label": "Total Income", "normalized_label": "total income", "amount": Decimal("0"),
            "section": "", "normalized_section": "", "row_type": "calculated",
            "component_labels": [], "component_amounts": []}
    if len(parts) == 1 and parts[0] is income:
        return income
    return {
        "label": " + ".join(part["label"] for part in parts),
        "normalized_label": " + ".join(part["normalized_label"] for part in parts),
        "amount": sum((part["amount"] for part in parts), Decimal("0")),
        "section": "", "normalized_section": "", "row_type": "calculated",
        "component_labels": [part["label"] for part in parts],
        "component_amounts": [str(part["amount"]) for part in parts],
    }


def _xero_reconciled_cost_entry(revenue, net, explicit):
    """Costs are everything the P&L subtracts from revenue to reach Net Profit.

    Deriving them from the report's own totals includes every expense section
    (direct costs, overheads, depreciation, other expenses) whatever a
    founder's chart of accounts calls them, so revenue - costs always equals
    Xero's Net Profit.
    """
    if not revenue or not net:
        return explicit
    amount = revenue["amount"] - _signed_xero_net_amount(net)
    return {
        "label": "Total Income - Net Profit",
        "normalized_label": "total income - net profit",
        "amount": amount,
        "section": "",
        "normalized_section": "",
        "row_type": "calculated",
        "component_labels": (explicit or {}).get("component_labels") or ([explicit["label"]] if explicit else []),
        "component_amounts": (explicit or {}).get("component_amounts") or ([str(explicit["amount"])] if explicit else []),
        "reconciled_to_net_profit": True,
    }


def _parse_xero_profit_and_loss_report(payload: dict[str, Any]) -> dict[str, Any]:
    entries = _xero_report_entries(payload)
    income = next((entry for label in ("total income", "total trading income", "total revenue") for entry in entries if entry["normalized_label"] == label), None)
    other_income = _find_xero_report_amount(entries, ["Total Other Income", "Total Non-operating Income", "Total Other Revenue"])
    net = _find_xero_report_amount(entries, ["Net Profit", "Net Loss", "Net Profit/(Loss)", "Net Profit / (Loss)"])
    revenue = _xero_revenue_entry(income, other_income, net)
    cost_of_sales = _find_xero_report_amount(
        entries,
        [
            "Total Cost of Sales",
            "Total Cost of Goods Sold",
            "Total Direct Costs",
            "Cost of Sales",
            "Cost of Goods Sold",
        ],
    )
    operating_expenses = _find_xero_report_amount(
        entries,
        [
            "Total Operating Expenses",
            "Operating Expenses",
        ],
    )
    total_expenses = _find_xero_report_amount(
        entries,
        [
            "Total Expenses",
            "Expenses",
            "Total Expense",
        ],
    )
    explicit_costs = _xero_monthly_cost_entry(
        cost_of_sales=cost_of_sales,
        operating_expenses=operating_expenses,
        total_expenses=total_expenses,
    )
    return {
        "entries": entries,
        "revenue": revenue,
        "income": income,
        "other_income": other_income,
        "net": net,
        "cost_of_sales": _xero_report_amount_entry(cost_of_sales),
        "operating_expenses": _xero_report_amount_entry(operating_expenses or total_expenses),
        "monthly_costs": _xero_reconciled_cost_entry(revenue, net, explicit_costs),
    }


_BANK_SUMMARY_COLUMNS = {
    "opening balance": "opening",
    "cash received": "received",
    "cash spent": "spent",
    "closing balance": "closing",
}


def _parse_xero_bank_summary_report(payload: dict[str, Any]) -> dict[str, Any]:
    """Cash in and out across every bank account, as Xero's Bank Summary prints it.

    This is the report behind Xero's dashboard "Cash in and out" chart. Each
    account must reconcile (opening + received - spent = closing); a report that
    does not is returned without totals so the chart shows a gap, never a guess.
    """
    reports = payload.get("Reports") or payload.get("reports") or [] if isinstance(payload, dict) else []
    report = reports[0] if reports and isinstance(reports[0], dict) else {}
    columns: dict[str, int] = {}
    accounts: list[dict[str, Any]] = []
    total: Optional[dict[str, Decimal]] = None

    def cells_of(row):
        return [str((cell or {}).get("Value") or (cell or {}).get("value") or "").strip()
            for cell in (row.get("Cells") or row.get("cells") or []) if isinstance(cell, dict)]

    def read(values):
        result = {}
        for key, index in columns.items():
            amount = _report_decimal(values[index]) if index < len(values) else None
            if amount is None:
                return None
            result[key] = amount
        return result

    def visit(rows):
        nonlocal total
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            row_type = str(row.get("RowType") or row.get("row_type") or "").strip().lower()
            values = cells_of(row)
            if row_type == "header":
                for index, value in enumerate(values):
                    key = _BANK_SUMMARY_COLUMNS.get(_normalize_report_label(value))
                    if key:
                        columns[key] = index
            elif row_type in {"row", "summaryrow"} and len(columns) == 4 and values:
                amounts = read(values)
                if amounts is None:
                    continue
                if row_type == "summaryrow" or _normalize_report_label(values[0]) == "total":
                    total = amounts
                else:
                    accounts.append({"label": values[0], **amounts})
            visit(row.get("Rows") or row.get("rows"))

    visit(report.get("Rows") or report.get("rows") or [])
    if len(columns) != 4 or (not accounts and total is None):
        return {"cash_in": None, "cash_out": None, "accounts": [], "reconciled": False}

    def reconciles(item):
        return abs(item["opening"] + item["received"] - abs(item["spent"]) - item["closing"]) <= Decimal("0.01")

    if total is None:
        total = {key: sum((item[key] for item in accounts), Decimal("0")) for key in ("opening", "received", "spent", "closing")}
    reconciled = all(reconciles(item) for item in accounts) and reconciles(total)
    return {
        "cash_in": total["received"] if reconciled else None,
        "cash_out": abs(total["spent"]) if reconciled else None,
        "opening": total["opening"],
        "closing": total["closing"],
        "accounts": [item["label"] for item in accounts],
        "reconciled": reconciled,
    }


def _parse_xero_balance_sheet_report(payload: dict[str, Any]) -> dict[str, Any]:
    entries = _xero_report_entries(payload)
    cash = _find_xero_report_amount(
        entries,
        [
            "Total Bank",
            "Total Cash",
            "Cash and Cash Equivalents",
            "Total Cash and Cash Equivalents",
            "Cash at Bank",
            "Total Cash at Bank",
        ],
    )
    if cash is None:
        bank_entries = [
            entry for entry in entries
            if "bank" in entry["normalized_section"] and entry["normalized_label"].startswith("total")
        ]
        cash = bank_entries[-1] if bank_entries else None
    return {
        "entries": entries,
        "cash": cash,
    }


def _xero_connection_currency(connection, records: list[ExternalFinancialRecord]) -> str:
    currencies = sorted({
        record.currency
        for record in records
        if record.connection_id == connection.id and record.currency
    })
    return currencies[0] if len(currencies) == 1 else ""


def _xero_report_metadata(
    *,
    source_metric: str,
    warnings: list[str],
    report_name: str,
    start_date: Optional[date],
    end_date: date,
    entry: Optional[dict[str, Any]] = None,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return {
        "source_metric": source_metric,
        "warnings": warnings,
        "source_record_count": 0,
        "report_name": report_name,
        "report_start_date": start_date.isoformat() if start_date else None,
        "report_end_date": end_date.isoformat(),
        "report_row_label": entry.get("label") if entry else "",
        "report_row_section": entry.get("section") if entry else "",
        **(extra or {}),
    }


def build_xero_run_context(*, organization: Organization, start_date: date, end_date: date, connection_id=None) -> dict:
    records = (
        ExternalFinancialRecord.objects.filter(
            organization=organization,
            provider=ExternalServiceProvider.XERO,
        )
        .filter(**({"connection_id": connection_id} if connection_id is not None else {}))
        .exclude(connection__status=ExternalServiceConnectionStatus.DISCONNECTED)
        .order_by("-transaction_date", "-posted_at", "-id")
    )
    recurring_records = list(records.filter(record_type=ExternalFinancialRecord.RECORD_XERO_REPEATING_INVOICE)[:20])
    invoice_records = list(
        records.filter(
            record_type=ExternalFinancialRecord.RECORD_XERO_INVOICE,
            transaction_date__gte=start_date,
            transaction_date__lte=end_date,
        )[:20]
    )
    payment_records = list(
        records.filter(
            record_type=ExternalFinancialRecord.RECORD_XERO_PAYMENT,
            transaction_date__gte=start_date,
            transaction_date__lte=end_date,
        )
    )
    mrr = sum(
        (value for value in (_monthly_normalized_xero_amount(record) for record in recurring_records) if value is not None),
        Decimal("0"),
    )
    from startup_updates.evidence_contract import customer_receipt
    cash_collected = sum((record.amount or Decimal("0") for record in payment_records if customer_receipt(record)), Decimal("0"))
    currencies = sorted({record.currency for record in recurring_records + invoice_records + payment_records if record.currency})
    warnings = [
        "Use Xero as accounting validation and non-Stripe recurring revenue context; Stripe subscription data wins where both sources overlap."
    ]
    if len(currencies) > 1:
        warnings.append("Xero records include multiple currencies; do not combine them into one MRR value.")

    def summarize(record: ExternalFinancialRecord) -> dict:
        return {
            "date": record.transaction_date.isoformat() if record.transaction_date else None,
            "description": record.description,
            "contact": record.merchant_name,
            "amount": str(record.amount or Decimal("0")),
            "currency": record.currency,
            "status": record.status,
            "record_type": record.record_type,
        }

    return {
        "source": "xero",
        "purpose": "accounting_revenue_context",
        "period_start": start_date.isoformat(),
        "period_end": end_date.isoformat(),
        "estimated_mrr_from_repeating_invoices": str(mrr),
        "cash_collected": str(cash_collected),
        "currencies": currencies,
        "warnings": warnings,
        "recurring_invoices": [summarize(record) for record in recurring_records[:10]],
        "recent_sales_invoices": [summarize(record) for record in invoice_records[:10]],
        "recent_payments": [summarize(record) for record in payment_records[:10]],
    }


def _previous_month_start(month: date) -> date:
    if month.month == 1:
        return date(month.year - 1, 12, 1)
    return date(month.year, month.month - 1, 1)


def _decimal_sum(records: Iterable[ExternalFinancialRecord]) -> Decimal:
    return sum((record.amount or Decimal("0") for record in records), Decimal("0"))


def _format_decimal(value: Decimal, *, places: str = "0.01") -> str:
    return str(value.quantize(Decimal(places)))


def _format_money(value: Decimal, currency: str) -> str:
    amount = _format_decimal(value)
    return f"{currency} {amount}" if currency else amount


def _format_percent(value: Decimal) -> str:
    return f"{_format_decimal(value * Decimal('100'))}%"


def _record_ids(records: Iterable[ExternalFinancialRecord]) -> list[str]:
    return [str(record.external_record_id or record.id) for record in records]


def _metric_summary_metadata(
    *,
    source_metric: str,
    warnings: list[str],
    records: list[ExternalFinancialRecord],
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return {
        "source_metric": source_metric,
        "warnings": warnings,
        "source_record_count": len(records),
        **(extra or {}),
    }


def publish_xero_metric_observations(
    *,
    organization: Organization,
    run: Optional[ContentFactoryRun],
    start_date: date,
    end_date: date,
    connection_id: Optional[int] = None,
) -> dict[str, Any]:
    from integrations.services.source_accounts import metric_account_filter
    # A background sync must publish only its own tenant. Legacy callers with
    # several accounts need an explicit choice rather than combined totals.
    pins = (run.run_request or {}).get("source_connection_pins") if run else None
    if pins is not None:
        connection_id = pins.get("xero") or 0
    if connection_id is None:
        ids = list(ExternalServiceConnection.objects.filter(organization=organization,
            provider=ExternalServiceProvider.XERO).exclude(status="disconnected").values_list("pk", flat=True)[:2])
        if len(ids) != 1:
            return {"published_metric_count": 0, "warnings": ["Choose one Xero account before publishing financial metrics."]}
        connection_id = ids[0]
    records = list(
        ExternalFinancialRecord.objects.filter(
            organization=organization,
            provider=ExternalServiceProvider.XERO,
            connection_id=connection_id,
        )
        .exclude(connection__status=ExternalServiceConnectionStatus.DISCONNECTED)
        .order_by("transaction_date", "posted_at", "id")
    )
    recurring_records = [
        record for record in records
        if record.record_type == ExternalFinancialRecord.RECORD_XERO_REPEATING_INVOICE
    ]
    invoice_records = [
        record for record in records
        if record.record_type == ExternalFinancialRecord.RECORD_XERO_INVOICE
        and record.transaction_date
        and start_date <= record.transaction_date <= end_date
    ]
    payment_records = [
        record for record in records
        if record.record_type == ExternalFinancialRecord.RECORD_XERO_PAYMENT
        and record.transaction_date
        and start_date <= record.transaction_date <= end_date
        and customer_receipt(record)
    ]
    connections = list(
        ExternalServiceConnection.objects.filter(
            organization=organization,
            provider=ExternalServiceProvider.XERO,
            pk=connection_id,
        )
        .exclude(status=ExternalServiceConnectionStatus.DISCONNECTED)
        .order_by("id")
    )
    currencies = sorted({record.currency for record in recurring_records + invoice_records + payment_records if record.currency})
    warnings = [
        "Xero financial metrics are deterministic accounting context. Do not infer additional financial values."
    ]
    if len(currencies) > 1:
        warnings.append("Xero records include multiple currencies; metrics are emitted per currency.")

    current_month = _month_start(end_date)
    month_summaries: dict[str, dict[str, Any]] = {}
    saved_metric_ids: list[int] = []

    def records_for_currency(items: list[ExternalFinancialRecord], currency: str) -> list[ExternalFinancialRecord]:
        return [record for record in items if (record.currency or "") == currency]

    def records_for_month(items: list[ExternalFinancialRecord], month: date, currency: str) -> list[ExternalFinancialRecord]:
        return [
            record for record in items
            if (record.currency or "") == currency
            and record.transaction_date
            and _month_start(record.transaction_date) == month
        ]

    def save_metric(
        *,
        month: date,
        key: str,
        name: str,
        value_text: str,
        value_number: Optional[Decimal],
        unit: str,
        records_for_metric: list[ExternalFinancialRecord],
        summary: str,
        metadata: dict[str, Any],
        confidence: float = 1.0,
    ) -> None:
        metric, _created = StartupMetricObservation.objects.filter(
            metric_account_filter(organization, ExternalServiceProvider.XERO, connection_id)
        ).update_or_create(
            organization=organization,
            source_thread=None,
            source_provider=ExternalServiceProvider.XERO,
            metric_key=key,
            period_month=month,
            unit=unit,
            defaults={
                "run": run,
                "metric_name": name,
                "value_text": value_text,
                "value_number": value_number,
                "observed_at": timezone.now(),
                "confidence": confidence,
                "evidence_message_ids": [],
                "evidence_attachment_ids": [],
                "source_record_ids": _record_ids(records_for_metric),
                "source_metadata": {**metadata, "connection_id": connection_id},
                "summary": summary,
            },
        )
        saved_metric_ids.append(metric.id)

    def delete_report_metrics(month: date) -> None:
        StartupMetricObservation.objects.filter(
            metric_account_filter(organization, ExternalServiceProvider.XERO, connection_id),
            organization=organization,
            source_provider=ExternalServiceProvider.XERO,
            period_month=month,
            metric_key__in=XERO_REPORT_METRIC_KEYS,
        ).delete()

    for currency in currencies or [""]:
        currency_recurring = records_for_currency(recurring_records, currency)
        current_recurring_metrics = [
            record for record in currency_recurring
            if _xero_repeating_invoice_active_in_month(record, current_month)
        ]
        current_mrr = sum(
            (value for value in (_monthly_normalized_xero_amount(record) for record in current_recurring_metrics) if value is not None),
            Decimal("0"),
        )
        if current_recurring_metrics:
            save_metric(
                month=current_month,
                key="mrr",
                name="MRR",
                value_text=_format_money(current_mrr, currency),
                value_number=current_mrr,
                unit=currency,
                records_for_metric=current_recurring_metrics,
                summary="MRR calculated from active Xero repeating invoices.",
                metadata=_metric_summary_metadata(source_metric="xero_repeating_invoice_mrr", warnings=warnings, records=current_recurring_metrics),
            )
            save_metric(
                month=current_month,
                key="recurringInvoiceCount",
                name="Recurring invoice count",
                value_text=str(len(current_recurring_metrics)),
                value_number=Decimal(len(current_recurring_metrics)),
                unit="count",
                records_for_metric=current_recurring_metrics,
                summary="Active Xero repeating invoice count.",
                metadata=_metric_summary_metadata(source_metric="xero_recurring_invoice_count", warnings=warnings, records=current_recurring_metrics),
            )

        months_with_activity = sorted({
            _month_start(record.transaction_date)
            for record in invoice_records + payment_records
            if record.transaction_date and (record.currency or "") == currency
        })
        for month in months_with_activity:
            monthly_invoices = records_for_month(invoice_records, month, currency)
            monthly_payments = records_for_month(payment_records, month, currency)
            invoice_revenue = _decimal_sum(monthly_invoices)
            cash_collected = sum((record.amount or Decimal("0") for record in monthly_payments if customer_receipt(record)), Decimal("0"))

            if monthly_invoices:
                save_metric(
                    month=month,
                    key="invoiceRevenue",
                    name="Invoice revenue",
                    value_text=_format_money(invoice_revenue, currency),
                    value_number=invoice_revenue,
                    unit=currency,
                    records_for_metric=monthly_invoices,
                    summary="Sales invoice revenue calculated from Xero authorised and paid invoices.",
                    metadata=_metric_summary_metadata(source_metric="xero_invoice_revenue", warnings=warnings, records=monthly_invoices),
                )
                save_metric(
                    month=month,
                    key="invoiceCount",
                    name="Invoice count",
                    value_text=str(len(monthly_invoices)),
                    value_number=Decimal(len(monthly_invoices)),
                    unit="count",
                    records_for_metric=monthly_invoices,
                    summary="Sales invoice count from Xero.",
                    metadata=_metric_summary_metadata(source_metric="xero_invoice_count", warnings=warnings, records=monthly_invoices),
                )

            if monthly_payments:
                save_metric(
                    month=month,
                    key="cashCollected",
                    name="Cash collected",
                    value_text=_format_money(cash_collected, currency),
                    value_number=cash_collected,
                    unit=currency,
                    records_for_metric=monthly_payments,
                    summary="Cash collected calculated from Xero payments.",
                    metadata=_metric_summary_metadata(source_metric="xero_cash_collected", warnings=warnings, records=monthly_payments),
                )

            customer_ids = {
                record.merchant_name
                for record in monthly_invoices + monthly_payments
                if str(record.merchant_name or "").strip()
            }
            if customer_ids:
                save_metric(
                    month=month,
                    key="customerCount",
                    name="Customer count",
                    value_text=str(len(customer_ids)),
                    value_number=Decimal(len(customer_ids)),
                    unit="count",
                    records_for_metric=monthly_invoices + monthly_payments,
                    summary="Unique Xero customer contacts with sales invoices or payments in the month.",
                    metadata=_metric_summary_metadata(
                        source_metric="xero_customer_count",
                        warnings=warnings,
                        records=monthly_invoices + monthly_payments,
                        extra={"customer_names": sorted(customer_ids)},
                    ),
                )

            month_summaries.setdefault(month.isoformat(), {})[currency or "unknown"] = {
                "invoice_revenue": str(invoice_revenue),
                "cash_collected": str(cash_collected),
                "invoice_count": len(monthly_invoices),
                "payment_count": len(monthly_payments),
                "customer_count": len(customer_ids),
            }

    report_months = [
        current_month,
        _previous_month_start(current_month),
        _previous_month_start(_previous_month_start(current_month)),
    ]
    report_months = sorted(set(report_months) | {date.fromisoformat(value) for value in ((run.run_request or {}).get("draft_months", []) if run else [])})
    report_metrics_available = False
    for connection in connections:
        if not xero_has_report_scope(connection.scopes):
            warnings.append(
                "Xero reports scope is missing; reconnect Xero to calculate Revenue, Burn Rate, Runway, and Revenue Growth from accounting reports."
            )
            continue
        profit_and_loss_by_month: dict[date, dict[str, Any]] = {}
        report_evidence = {}
        from integrations.services.external_connectors import fetch_xero_accounting_report, fetch_xero_base_currency
        from startup_updates.evidence_contract import content_hash
        try:
            currency = fetch_xero_base_currency(connection)
        except Exception as exc:
            warnings.append(f"Xero reporting currency could not be verified: {type(exc).__name__}.")
            continue
        for month in report_months:
            cutoff = min(end_date, _month_end(month))
            try:
                month_payload = fetch_xero_accounting_report(connection, "ProfitAndLoss",
                    params={"fromDate": month.isoformat(), "toDate": cutoff.isoformat(), "paymentsOnly": "false", "standardLayout": "true"})
                profit_and_loss_by_month[month] = _parse_xero_profit_and_loss_report(month_payload)
                report_evidence[month] = {"report_hash": content_hash(month_payload),
                    "report_payload": month_payload, "accounting_basis": "accrual",
                    "fetched_at": timezone.now().isoformat()}
            except Exception as exc:
                warnings.append(f"Xero Profit and Loss unavailable for {month.isoformat()}: {type(exc).__name__}. Cached values require confirmation.")
        balance_payload = {}
        try:
            balance_cutoff = min(end_date, _month_end(current_month))
            balance_payload = fetch_xero_accounting_report(connection, "BalanceSheet",
                params={"date": balance_cutoff.isoformat(), "paymentsOnly": "false", "standardLayout": "true"})
            if _xero_balance_sheet_date(balance_payload) != balance_cutoff:
                # Xero's Balance Sheet endpoint returns the end of the requested
                # month. It cannot establish an in-month cash/runway observation.
                balance_payload = {}
                warnings.append("Xero Balance Sheet reporting date does not match the source cutoff; cash and runway are unavailable for that cutoff.")
        except Exception as exc:
            warnings.append(f"Xero Balance Sheet unavailable: {type(exc).__name__}.")
        cash_by_month: dict[date, tuple[dict[str, Any], dict[str, Any]]] = {}
        if xero_has_cash_report_scope(connection.scopes):
            for month in report_months:
                cutoff = min(end_date, _month_end(month))
                try:
                    cash_payload = fetch_xero_accounting_report(connection, "BankSummary",
                        params={"fromDate": month.isoformat(), "toDate": cutoff.isoformat()})
                    cash_by_month[month] = (_parse_xero_bank_summary_report(cash_payload), {
                        "report_hash": content_hash(cash_payload), "report_payload": cash_payload,
                        "accounting_basis": "cash", "fetched_at": timezone.now().isoformat()})
                except Exception as exc:
                    warnings.append(f"Xero Bank Summary unavailable for {month.isoformat()}: {type(exc).__name__}.")
        else:
            warnings.append("Reconnect Xero to allow the Bank Summary report for cash in and out.")
        for report_month, (cash, evidence) in cash_by_month.items():
            for key, name, field, metric in (("cashIn", "Cash in", "cash_in", "xero_bank_summary_cash_in"),
                    ("cashOut", "Cash out", "cash_out", "xero_bank_summary_cash_out")):
                if cash.get(field) is None:
                    continue
                save_metric(
                    month=report_month, key=key, name=name,
                    value_text=_format_money(cash[field], currency), value_number=cash[field], unit=currency,
                    records_for_metric=[],
                    summary=f"{name} across all bank accounts from the Xero Bank Summary report.",
                    metadata=_xero_report_metadata(
                        source_metric=metric, warnings=warnings, report_name="BankSummary",
                        start_date=report_month, end_date=min(end_date, _month_end(report_month)),
                        extra={**evidence, "connection_id": connection.id, "source_currency": currency,
                            "bank_accounts": cash.get("accounts", []),
                            "calculation_basis": f"bank_summary_total_{field}"},
                    ),
                )
        report_metrics_available = report_metrics_available or bool(profit_and_loss_by_month)
        current_report = profit_and_loss_by_month.get(current_month) or {}
        previous_report = profit_and_loss_by_month.get(_previous_month_start(current_month)) or {}
        current_revenue = current_report.get("revenue")
        previous_revenue = previous_report.get("revenue")
        operating_expenses = current_report.get("operating_expenses")
        cost_of_sales = current_report.get("cost_of_sales")
        current_report_labels = _xero_report_entry_labels(current_report.get("entries") or [])
        for report_month, report in profit_and_loss_by_month.items():
            revenue = report.get("revenue")
            report_monthly_costs = report.get("monthly_costs")
            report_net = report.get("net")
            if report_net and _signed_xero_net_amount(report_net) >= 0:
                # A successful profitable report supersedes obsolete loss
                # estimates. Failed refreshes never reach this cleanup.
                StartupMetricObservation.objects.filter(
                    metric_account_filter(organization, ExternalServiceProvider.XERO, connection_id),
                    organization=organization, source_provider=ExternalServiceProvider.XERO,
                    period_month=report_month, unit=currency,
                    metric_key__in=["burnRate", "runway"],
                ).delete()
            report_entries = report.get("entries") or []
            report_labels = _xero_report_entry_labels(report.get("entries") or [])
            income_rows = _xero_report_breakdown_rows(
                report_entries,
                section_terms=("income", "revenue"),
            )
            expense_rows = _xero_report_breakdown_rows(
                report_entries,
                section_terms=("expense", "cost of sales", "cost of goods", "direct cost"),
            )
            shared_detail = {
                "connection_id": connection.id,
                "source_currency": currency,
                **report_evidence.get(report_month, {}),
                "parsed_row_labels": report_labels,
                "income_rows": income_rows,
                "expense_rows": expense_rows,
            }
            if revenue:
                save_metric(
                    month=report_month,
                    key="revenue",
                    name="Revenue",
                    value_text=_format_money(revenue["amount"], currency),
                    value_number=revenue["amount"],
                    unit=currency,
                    records_for_metric=[],
                    summary="Revenue calculated from Xero Profit and Loss total income plus other income.",
                    metadata=_xero_report_metadata(
                        source_metric="xero_profit_and_loss_revenue",
                        warnings=warnings,
                        report_name="ProfitAndLoss",
                        start_date=report_month,
                        end_date=min(end_date, _month_end(report_month)),
                        entry=revenue,
                        extra={**shared_detail, "calculation_basis": "profit_and_loss_total_income_plus_other_income",
                            "component_labels": revenue.get("component_labels", []),
                            "component_amounts": revenue.get("component_amounts", [])},
                    ),
                )
            if report_monthly_costs:
                save_metric(
                    month=report_month,
                    key="monthlyCosts",
                    name="Monthly costs",
                    value_text=_format_money(report_monthly_costs["amount"], currency),
                    value_number=report_monthly_costs["amount"],
                    unit=currency,
                    records_for_metric=[],
                    summary="Monthly costs calculated from Xero Profit and Loss expense rows.",
                    metadata=_xero_report_metadata(
                        source_metric="xero_profit_and_loss_monthly_costs",
                        warnings=warnings,
                        report_name="ProfitAndLoss",
                        start_date=report_month,
                        end_date=min(end_date, _month_end(report_month)),
                        entry=report_monthly_costs,
                        extra={
                            **shared_detail,
                            "calculation_basis": "total_income_minus_net_profit" if report_monthly_costs.get("reconciled_to_net_profit")
                                else "cost_of_sales_plus_operating_expenses_when_available_otherwise_total_expenses",
                            "component_labels": report_monthly_costs.get("component_labels", []),
                            "component_amounts": report_monthly_costs.get("component_amounts", []),
                        },
                    ),
                )
            if report_net:
                net_amount = _signed_xero_net_amount(report_net)
                save_metric(
                    month=report_month,
                    key="netProfitLoss",
                    name="Net surplus / (deficit)",
                    value_text=_format_money(net_amount, currency),
                    value_number=net_amount,
                    unit=currency,
                    records_for_metric=[],
                    summary="Net surplus or deficit calculated from Xero Profit and Loss.",
                    metadata=_xero_report_metadata(
                        source_metric="xero_profit_and_loss_net",
                        warnings=warnings,
                        report_name="ProfitAndLoss",
                        start_date=report_month,
                        end_date=min(end_date, _month_end(report_month)),
                        entry=report_net,
                        extra={**shared_detail, "calculation_basis": "profit_and_loss_net_profit_or_loss"},
                    ),
                )
        if operating_expenses:
            save_metric(
                month=current_month,
                key="operatingExpenses",
                name="Operating expenses",
                value_text=_format_money(operating_expenses["amount"], currency),
                value_number=operating_expenses["amount"],
                unit=currency,
                records_for_metric=[],
                summary="Operating expenses calculated from Xero Profit and Loss expense rows.",
                metadata=_xero_report_metadata(
                    source_metric="xero_profit_and_loss_operating_expenses",
                    warnings=warnings,
                    report_name="ProfitAndLoss",
                    start_date=current_month,
                    end_date=min(end_date, _month_end(current_month)),
                    entry=operating_expenses,
                    extra={
                        **report_evidence.get(current_month, {}),
                        "connection_id": connection.id,
                        "source_currency": currency,
                        "parsed_row_labels": current_report_labels,
                        "calculation_basis": "profit_and_loss_operating_or_total_expenses",
                    },
                ),
            )
        if cost_of_sales:
            save_metric(
                month=current_month,
                key="costOfSales",
                name="Cost of sales",
                value_text=_format_money(cost_of_sales["amount"], currency),
                value_number=cost_of_sales["amount"],
                unit=currency,
                records_for_metric=[],
                summary="Cost of sales calculated from Xero Profit and Loss cost rows.",
                metadata=_xero_report_metadata(
                    source_metric="xero_profit_and_loss_cost_of_sales",
                    warnings=warnings,
                    report_name="ProfitAndLoss",
                    start_date=current_month,
                    end_date=min(end_date, _month_end(current_month)),
                    entry=cost_of_sales,
                    extra={
                        **report_evidence.get(current_month, {}),
                        "connection_id": connection.id,
                        "source_currency": currency,
                        "parsed_row_labels": current_report_labels,
                        "calculation_basis": "profit_and_loss_cost_of_sales",
                    },
                ),
            )
        if end_date < _month_end(current_month):
            StartupMetricObservation.objects.filter(
                metric_account_filter(organization, ExternalServiceProvider.XERO, connection_id),
                organization=organization, period_month=current_month,
                metric_key="revenueGrowthRate", source_provider=ExternalServiceProvider.XERO).delete()
        if end_date >= _month_end(current_month) and current_revenue and previous_revenue and previous_revenue["amount"] > 0:
            growth = (current_revenue["amount"] - previous_revenue["amount"]) / previous_revenue["amount"]
            save_metric(
                month=current_month,
                key="revenueGrowthRate",
                name="Revenue growth rate",
                value_text=_format_percent(growth),
                value_number=growth,
                unit="ratio",
                records_for_metric=[],
                summary="Revenue growth calculated from current and previous Xero Profit and Loss total income.",
                metadata=_xero_report_metadata(
                    source_metric="xero_profit_and_loss_revenue_growth",
                    warnings=warnings,
                    report_name="ProfitAndLoss",
                    start_date=_previous_month_start(current_month),
                    end_date=min(end_date, _month_end(current_month)),
                    entry=current_revenue,
                    extra={
                        **report_evidence.get(current_month, {}),
                        "comparison_report_hash": report_evidence.get(_previous_month_start(current_month), {}).get("report_hash"),
                        "connection_id": connection.id,
                        "source_currency": currency,
                        "previous_month": _previous_month_start(current_month).isoformat(),
                        "previous_revenue": str(previous_revenue["amount"]),
                        "current_revenue": str(current_revenue["amount"]),
                        "parsed_row_labels": current_report_labels,
                        "calculation_basis": "current_month_total_income_minus_previous_month_total_income_divided_by_previous_month_total_income",
                    },
                ),
            )
        current_net = current_report.get("net")
        current_burn: Optional[Decimal] = None
        if current_net:
            amount = _signed_xero_net_amount(current_net)
            if amount < 0:
                current_burn = abs(amount)
        if current_burn and current_burn > 0:
            save_metric(
                month=current_month,
                key="burnRate",
                name="Accounting loss",
                value_text=_format_money(current_burn, currency),
                value_number=current_burn,
                unit=currency,
                records_for_metric=[],
                summary="Burn rate calculated as positive net accounting loss from Xero Profit and Loss.",
                metadata=_xero_report_metadata(
                    source_metric="xero_profit_and_loss_accounting_burn",
                    warnings=warnings,
                    report_name="ProfitAndLoss",
                    start_date=current_month,
                    end_date=min(end_date, _month_end(current_month)),
                    entry=current_net,
                    extra={
                        "connection_id": connection.id,
                        "source_currency": currency,
                        "parsed_row_labels": current_report_labels,
                        "calculation_basis": "positive_net_loss",
                    },
                ),
            )
        trailing_burns: list[Decimal] = []
        for month in report_months:
            net_entry = (profit_and_loss_by_month.get(month) or {}).get("net")
            if not net_entry:
                continue
            amount = _signed_xero_net_amount(net_entry)
            if amount < 0:
                trailing_burns.append(abs(amount))
        balance = _parse_xero_balance_sheet_report(balance_payload)
        cash_entry = balance.get("cash")
        if cash_entry and cash_entry["amount"] > 0 and trailing_burns:
            average_burn = sum(trailing_burns, Decimal("0")) / Decimal(len(trailing_burns))
            if average_burn > 0:
                runway_months = cash_entry["amount"] / average_burn
                runway_value_number = runway_months.quantize(Decimal("0.0001"))
                runway_text = f"{_format_decimal(runway_months, places='0.1')} months"
                save_metric(
                    month=current_month,
                    key="runway",
                    name="Accounting runway estimate",
                    value_text=runway_text,
                    value_number=runway_value_number,
                    unit="months",
                    records_for_metric=[],
                    summary="Runway calculated from Xero Balance Sheet cash divided by trailing accounting burn.",
                    metadata=_xero_report_metadata(
                        source_metric="xero_balance_sheet_runway",
                        warnings=warnings,
                        report_name="BalanceSheet",
                        start_date=None,
                        end_date=min(end_date, _month_end(current_month)),
                        entry=cash_entry,
                        extra={
                            "connection_id": connection.id,
                            "source_currency": currency,
                            "cash_balance": str(cash_entry["amount"]),
                            "average_burn": str(average_burn),
                            "burn_month_count": len(trailing_burns),
                            "parsed_row_labels": _xero_report_entry_labels(balance.get("entries") or []),
                            "calculation_basis": "cash_balance_divided_by_trailing_positive_net_loss",
                        },
                    ),
                )

    if report_metrics_available:
        month_summaries.setdefault(current_month.isoformat(), {}).setdefault("reports", {})["available"] = True

    return {
        "source": "xero",
        "published_metric_ids": saved_metric_ids,
        "published_metric_count": len(saved_metric_ids),
        "months": month_summaries,
        "currencies": currencies,
        "warnings": warnings,
        "needs_review": bool(len(currencies) > 1),
    }


FINANCIAL_SNAPSHOT_SCHEMA_VERSION = "1"
FINANCIAL_REVENUE_MIX_CATEGORIES = (
    ("sponsorships_grants", "Sponsorships & Grants"),
    ("ticket_sales", "Ticket Sales"),
    ("programs_services", "Programs / Services"),
    ("tech_projects", "Tech Projects"),
    ("other", "Other / unclassified"),
)


def _financial_snapshot_number(value: Decimal | int | float | str | None) -> float:
    try:
        return float(Decimal(str(value or "0")).quantize(Decimal("0.01")))
    except (InvalidOperation, TypeError, ValueError):
        return 0.0


def _xero_payload_list(payload: dict[str, Any], *keys: str) -> list[dict[str, Any]]:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _xero_line_amount(line: dict[str, Any]) -> Decimal:
    for key in ("LineAmount", "line_amount", "SubTotal", "sub_total", "Total", "total"):
        amount = _report_decimal(line.get(key))
        if amount is not None:
            return abs(amount)
    quantity = _report_decimal(line.get("Quantity") or line.get("quantity"))
    unit_amount = _report_decimal(line.get("UnitAmount") or line.get("unit_amount"))
    if quantity is not None and unit_amount is not None:
        return abs(quantity * unit_amount)
    return Decimal("0")


def _xero_record_line_items(record: ExternalFinancialRecord) -> list[dict[str, Any]]:
    payload = record.raw_payload if isinstance(record.raw_payload, dict) else {}
    items = _xero_payload_list(payload, "LineItems", "line_items")
    if items:
        return items
    amount = _report_decimal(
        payload.get("SubTotal")
        or payload.get("sub_total")
        or payload.get("Total")
        or payload.get("total")
        or record.amount
    )
    return [{"Description": record.description, "LineAmount": str(abs(amount or Decimal("0")))}]


def _xero_line_tracking(line: dict[str, Any]) -> list[tuple[str, str]]:
    tracking = _xero_payload_list(line, "Tracking", "tracking")
    values: list[tuple[str, str]] = []
    for item in tracking:
        name = str(item.get("Name") or item.get("name") or "").strip()
        option = str(item.get("Option") or item.get("option") or "").strip()
        if name and option:
            values.append((name, option))
    return values


def _xero_line_search_text(record: ExternalFinancialRecord, line: dict[str, Any]) -> str:
    item = line.get("Item") or line.get("item") or {}
    item = item if isinstance(item, dict) else {}
    return " ".join(
        str(value or "")
        for value in (
            line.get("AccountName"),
            line.get("account_name"),
            line.get("AccountCode"),
            line.get("account_code"),
            line.get("Description"),
            line.get("description"),
            item.get("Name"),
            item.get("name"),
            record.description,
            record.merchant_name,
        )
    ).lower()


def _classify_financial_revenue(text: str) -> str:
    if any(term in text for term in ("sponsor", "grant", "subsid", "funding contribution")):
        return "sponsorships_grants"
    if any(term in text for term in ("ticket", "admission", "humanitix", "eventbrite", "luma")):
        return "ticket_sales"
    if any(term in text for term in ("tech project", "software", "development", "implementation", "engineering", "build project")):
        return "tech_projects"
    if any(term in text for term in ("program", "service", "workshop", "training", "consult", "membership", "facilitat")):
        return "programs_services"
    return "other"


def _xero_line_category_label(record: ExternalFinancialRecord, line: dict[str, Any]) -> str:
    for value in (
        line.get("AccountName"),
        line.get("account_name"),
        line.get("Description"),
        line.get("description"),
        line.get("AccountCode"),
        line.get("account_code"),
        record.description,
    ):
        label = str(value or "").strip()
        if label:
            return label[:100]
    return "Other"


def _financial_metric_lookup(
    metrics: list[StartupMetricObservation],
    *,
    month: date,
    key: str,
    currency: str,
) -> Optional[StartupMetricObservation]:
    candidates = [metric for metric in metrics if metric.period_month == month and metric.metric_key == key]
    if currency:
        currency_candidates = [metric for metric in candidates if metric.unit == currency]
        candidates = currency_candidates
    return candidates[0] if candidates else None


def _financial_revenue_rows_from_metric(metric: Optional[StartupMetricObservation]) -> list[tuple[str, Decimal]]:
    metadata = metric.source_metadata if metric and isinstance(metric.source_metadata, dict) else {}
    rows = metadata.get("income_rows") or []
    parsed: list[tuple[str, Decimal]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or "").strip()
        amount = _report_decimal(row.get("amount"))
        if label and amount is not None:
            parsed.append((label, abs(amount)))
    return parsed


def _verified_chart_amount(metric) -> Optional[Decimal]:
    """The amount a verified observation's own source report supports, else None.

    Xero amounts are recomputed from the hash-verified report with today's
    parsers, so an observation saved before a parser fix still charts the
    report's correct total instead of disappearing.
    """
    metadata = metric.source_metadata or {}
    if metric.source_provider == "financial":
        valid = (metric.metric_key == "revenue" and metadata.get("definition_version") == 2
            and metadata.get("basis") == "paid_stripe_invoice_sales_excluding_tax")
        return metric.value_number if valid else None
    if metric.source_provider != "xero":
        return None
    from startup_updates.evidence_contract import content_hash
    payload = metadata.get("report_payload")
    cash_key = {"cashIn": ("cash_in", "xero_bank_summary_cash_in"), "cashOut": ("cash_out", "xero_bank_summary_cash_out")}.get(metric.metric_key)
    if not payload or content_hash(payload) != metadata.get("report_hash") or metadata.get("accounting_basis") != ("cash" if cash_key else "accrual"):
        return None
    try:
        start = date.fromisoformat(metadata.get("report_start_date", ""))
        end = date.fromisoformat(metadata.get("report_end_date", ""))
    except (TypeError, ValueError):
        return None
    if start != metric.period_month or not start <= end <= _month_end(start):
        return None
    if cash_key:
        field, source_metric = cash_key
        amount = _parse_xero_bank_summary_report(payload).get(field)
        return amount if amount is not None and metadata.get("source_metric") == source_metric else None
    parsed = _parse_xero_profit_and_loss_report(payload)
    key, source_metric = {
        "revenue": ("revenue", "xero_profit_and_loss_revenue"),
        "monthlyCosts": ("monthly_costs", "xero_profit_and_loss_monthly_costs"),
        "netProfitLoss": ("net", "xero_profit_and_loss_net"),
    }.get(metric.metric_key, (None, None))
    entry = parsed.get(key)
    amount = _signed_xero_net_amount(entry) if key == "net" and entry else entry.get("amount") if entry else None
    return amount if entry and metadata.get("source_metric") == source_metric else None


def _verified_chart_observation(metric):
    """Legacy observations cannot become verified history just by being frozen."""
    amount = _verified_chart_amount(metric)
    return amount is not None and metric.value_number == amount


def build_monthly_financial_snapshot(
    *,
    organization: Organization,
    target_month: date,
    as_of_date: Optional[date] = None,
    source_providers=None,
    connection_pins=None,
) -> Optional[dict[str, Any]]:
    """Build a frozen, chart-ready snapshot from cached Xero data only.

    This function deliberately performs no connector requests, so adding the
    financial brief cannot extend the browser draft-start request.
    """
    target_month = _month_start(target_month)
    profile, _ = StartupProfile.objects.get_or_create(organization=organization)
    currency = profile.default_currency
    months = iter_recent_month_starts(12, reference=target_month)
    from django.db.models import Case, F, Value, When, Window
    from django.db.models.functions import RowNumber
    from startup_updates.connection_scope import metric_in_scope

    providers = {"xero", "financial"}
    if source_providers is not None:
        providers.intersection_update(source_providers)
    # Rank the choices in one database snapshot. Across the two supported
    # providers Xero outranks the Stripe fallback, then recency and row ID
    # break ties, exactly as in the chart. Cash is verified from Xero only.
    observations = StartupMetricObservation.objects.filter(
        organization=organization, period_month__in=months, unit=currency,
        source_provider__in=providers,
        metric_key__in=("revenue", "monthlyCosts", "netProfitLoss", "cashIn", "cashOut"),
    ).only("period_month", "metric_key", "source_provider", "source_metadata", "value_number", "observed_at", "unit").annotate(
        candidate_rank=Window(RowNumber(), partition_by=[F("period_month"), F("metric_key")],
            order_by=[Case(When(source_provider="xero", then=Value(0)), default=Value(1)).asc(),
                      F("observed_at").desc(), F("pk").desc()]),
    ).order_by("candidate_rank")
    selected = {}
    unresolved = set()
    for metric in observations.iterator(chunk_size=4):
        identity = metric.period_month, metric.metric_key
        if metric.candidate_rank == 1:
            unresolved.add(identity)
        elif not unresolved:
            break
        if identity not in unresolved or not metric_in_scope(metric, connection_pins):
            continue
        amount = _verified_chart_amount(metric)
        if amount is not None:
            selected[identity] = metric, amount
            unresolved.remove(identity)
    performance = []
    cash_rows = []
    source_reports = {}
    for month in months:
        values = {}
        evidence = {}
        partial = False
        for key, output in (("revenue", "income"), ("monthlyCosts", "expenses"), ("netProfitLoss", "net")):
            chosen, amount = selected.get((month, key), (None, None))
            values[output] = float(amount) if chosen else None
            if chosen:
                metadata = chosen.source_metadata or {}
                evidence[output] = {"observation_id": chosen.pk, "source_provider": chosen.source_provider,
                    "observed_at": chosen.observed_at.isoformat() if chosen.observed_at else None, "unit": chosen.unit,
                    "timezone": metadata.get("timezone") or profile.reporting_timezone,
                    **{key: metadata[key] for key in ("connection_id", "connection_ids", "source_metric", "report_hash", "report_start_date", "report_end_date", "accounting_basis", "definition_version", "basis", "limitations") if key in metadata}}
                if metadata.get("report_hash"):
                    source_reports[metadata["report_hash"]] = metadata["report_payload"]
                    partial |= date.fromisoformat(metadata["report_end_date"]) < _month_end(month)
        performance.append({"month": month.isoformat(), **values,
            "is_partial": partial or (month == target_month and (as_of_date or timezone.localdate()) < _month_end(month)),
            "metric_evidence": evidence,
            "basis": "recorded_metrics"})
        # Cash in and out (Xero Bank Summary) travel beside the accrual rows so
        # one saved chart can show either basis without another provider call.
        cash_row = {"month": month.isoformat(), "metric_evidence": {}}
        for key, output in (("cashIn", "cash_in"), ("cashOut", "cash_out")):
            chosen, amount = selected.get((month, key), (None, None))
            cash_row[output] = str(amount) if chosen else None
            if chosen:
                metadata = chosen.source_metadata or {}
                cash_row["metric_evidence"][output] = {"source_provider": chosen.source_provider, "unit": chosen.unit,
                    "timezone": metadata.get("timezone") or profile.reporting_timezone,
                    **{key: metadata[key] for key in ("connection_id", "source_metric", "report_hash", "report_start_date", "report_end_date", "accounting_basis") if key in metadata}}
                source_reports[metadata["report_hash"]] = metadata["report_payload"]
        if cash_row["metric_evidence"]:
            cash_rows.append(cash_row)
    if not any(point[field] is not None for point in performance for field in ("income", "expenses", "net")) and not cash_rows:
        return None
    return {
        "schema_version": 2, "target_month": target_month.isoformat(),
        "as_of_date": (as_of_date or timezone.localdate()).isoformat(), "currency": currency,
        "generated_at": timezone.now().isoformat(), "performance": performance,
        "cash": cash_rows,
        "source_reports": source_reports,
        "revenue_mix": [], "event_contribution": [], "overhead": [],
        "data_quality": {"warnings": ["Missing or unverified historical periods remain unknown. Category allocations are not inferred."],
            "calculation_basis": "Accounting revenue from Xero, otherwise paid Stripe sales. Sources are never summed."},
    }


def build_slack_run_context(
    *,
    organization: Organization,
    connection: Optional[ExternalServiceConnection],
    selected_channel_ids: Optional[list[str]] = None,
) -> dict:
    if connection is None:
        return {
            "source": "slack",
            "purpose": "selected_channel_operating_context",
            "selected_channel_ids": [],
            "selected_channel_count": 0,
            "selected_channels": [],
            "warnings": ["Slack was selected but no exact connection is available."],
        }
    queryset = slack_source_queryset(SlackChannelSelection).filter(
        organization=organization,
        connection=connection,
    )
    if selected_channel_ids is not None:
        queryset = queryset.filter(channel_id__in=selected_channel_ids)
    else:
        queryset = queryset.filter(selected=True)
    channels = [
        {
            "channel_id": selection.channel_id,
            "channel_name": selection.channel_name,
            "is_private": bool(selection.is_private),
            "last_synced_at": selection.last_synced_at.isoformat() if selection.last_synced_at else None,
        }
        for selection in queryset.order_by("channel_name", "channel_id")
    ]
    context = {
        "source": "slack",
        "purpose": "selected_channel_operating_context",
        "selected_channel_ids": [channel["channel_id"] for channel in channels],
        "selected_channel_count": len(channels),
        "selected_channels": channels,
        "warnings": [] if channels else ["Slack was selected but no channels are selected."],
    }
    context["authority"] = slack_run_authority_for_connection(connection).as_dict()
    return context


def _slack_connection_candidate_for_run(
    *,
    run: ContentFactoryRun,
    organization: Organization,
    binding: UserStartupBinding,
) -> Optional[ExternalServiceConnection]:
    """Resolve ids only; the caller must lock and revalidate the candidate."""

    from integrations.services.external_connectors import ConnectorOAuthError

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
        return ExternalServiceConnection.objects.filter(
            pk=expected.connection_id,
            user_id=expected.user_id,
            organization_id=expected.organization_id,
            provider=ExternalServiceProvider.SLACK,
        ).first()
    from integrations.services.source_accounts import connection_for_run
    return connection_for_run(run, binding.user, organization, "slack")


def pin_startup_update_run_slack_authority(
    *,
    run: ContentFactoryRun,
    organization: Organization,
    binding: UserStartupBinding,
) -> ContentFactoryRun:
    """Pin a Slack-input run at the canonical connector lock boundary.

    A run with no currently connected Slack credential remains explicitly
    unpinned and source-unavailable. Once a credential exists, creation and
    refresh pin it before the run can be dispatched or reused.
    """

    from integrations.services.external_connectors import (
        ConnectorOAuthError,
        _lock_slack_connection_authority,
        _slack_connection_authority,
    )

    candidate = _slack_connection_candidate_for_run(
        run=run,
        organization=organization,
        binding=binding,
    )
    if candidate is None:
        if slack_run_authority_is_present(run.run_request):
            raise ConnectorOAuthError(
                "The Slack authority for this startup-update run is no longer available."
            )
        return run

    captured = _slack_connection_authority(candidate)
    with transaction.atomic():
        connection = _lock_slack_connection_authority(captured)
        authority = slack_run_authority_for_connection(connection)
        locked_run = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        if locked_run.status == ContentFactoryRunStatus.CANCELLED:
            raise ConnectorOAuthError(
                "This startup-update run was cancelled after Slack disconnected. Start a new run."
            )
        request_payload = dict(locked_run.run_request or {})
        if str(request_payload.get("binding_id") or "") != str(binding.pk):
            raise ConnectorOAuthError(
                "The startup-update binding changed while Slack authority was being locked."
            )
        locked_expected = slack_run_authority_from_request(request_payload)
        if locked_expected is None and slack_run_authority_is_present(request_payload):
            raise ConnectorOAuthError(
                "This startup-update run has an invalid Slack authority. Start a new run."
            )
        if locked_expected is not None and locked_expected != authority:
            raise ConnectorOAuthError(
                "Slack authorization changed after this startup-update run began. Start a new run."
            )

        request_payload = pin_slack_run_authority(request_payload, authority)
        channel_ids = list(
            slack_source_queryset(SlackChannelSelection).filter(
                connection=connection,
                selected=True,
            ).values_list("channel_id", flat=True)
        )
        if "automatic_source_scope" in request_payload:
            requested_ids = request_payload["automatic_source_scope"].get("slack", [])
            channel_ids = list(slack_source_queryset(SlackChannelSelection).filter(
                connection=connection, channel_id__in=requested_ids,
            ).values_list("channel_id", flat=True))
        request_payload["slack_channel_ids"] = channel_ids
        external_context = dict(request_payload.get("external_context") or {})
        external_context[ExternalServiceProvider.SLACK] = build_slack_run_context(
            organization=organization,
            connection=connection,
            selected_channel_ids=channel_ids,
        )
        request_payload["external_context"] = external_context
        locked_run.run_request = request_payload
        locked_run.save(update_fields=("run_request", "updated_at"))

    run.run_request = locked_run.run_request
    run.updated_at = locked_run.updated_at
    return run


def build_linear_run_context(*, organization: Organization, selected_project_ids: Optional[list[str]] = None) -> dict:
    queryset = LinearProjectSelection.objects.filter(
        organization=organization,
    ).exclude(connection__status=ExternalServiceConnectionStatus.DISCONNECTED)
    if selected_project_ids is not None:
        queryset = queryset.filter(linear_project_id__in=selected_project_ids)
    else:
        queryset = queryset.filter(selected=True)
    projects = [
        {
            "project_id": selection.linear_project_id,
            "project_name": selection.project_name,
            "status": selection.project_status,
            "health": selection.project_health,
            "last_synced_at": selection.last_synced_at.isoformat() if selection.last_synced_at else None,
        }
        for selection in queryset.order_by("project_name", "linear_project_id")
    ]
    project_ids = [project["project_id"] for project in projects]
    artifacts = LinearProjectArtifact.objects.filter(
        organization=organization,
        linear_project_id__in=project_ids,
    )
    issue_count = LinearIssueArtifact.objects.filter(organization=organization, project__in=artifacts).count()
    update_count = LinearProjectUpdateArtifact.objects.filter(organization=organization, project__in=artifacts).count()
    return {
        "source": "linear",
        "purpose": "recent_project_activity_context",
        "warning": "Linear is project-management context only and is not financial truth.",
        "project_selection_mode": "recent_activity",
        "activity_window_days": 30,
        "selected_project_ids": project_ids,
        "selected_project_count": len(projects),
        "selected_projects": projects,
        "cached_project_count": artifacts.count(),
        "cached_issue_count": issue_count,
        "cached_update_count": update_count,
        "warnings": [],
    }


def latest_external_connection_for_startup(*, user, organization: Organization, provider: str) -> Optional[ExternalServiceConnection]:
    """Resolve the owner's selected report account within this startup."""
    from integrations.services.source_accounts import report_connection
    return report_connection(user.external_service_connections.filter(
        provider=provider, organization=organization,
    ).exclude(status=ExternalServiceConnectionStatus.DISCONNECTED),
        user=user, organization=organization, provider=provider)


def build_notion_run_context(*, organization: Organization, connection_id=None) -> dict:
    connection = (
        ExternalServiceConnection.objects.filter(
            organization=organization,
            provider=ExternalServiceProvider.NOTION,
        )
        .filter(**({"pk": connection_id} if connection_id is not None else {}))
        .exclude(status=ExternalServiceConnectionStatus.DISCONNECTED)
        .only("id", "account_label", "last_synced_at")
        .annotate(previous_partial=F("sync_cursor__startup_update_index_partial"))
        .order_by("-updated_at", "-id")
        .first()
    )
    return {
        "source": "notion",
        "purpose": "founder_workspace_context",
        "scope": "whole_accessible_workspace",
        "connection_id": connection.id if connection else None,
        "workspace": connection.account_label if connection else "",
        "last_synced_at": connection.last_synced_at.isoformat() if connection and connection.last_synced_at else None,
        "index_partial": bool(connection.previous_partial) if connection and connection.previous_partial is not None else True,
        "warnings": [] if connection else ["Notion was selected but no Notion connection is available."],
    }


def build_google_analytics_run_context(*, organization: Organization, property_ids=None, connection_id=None) -> dict:
    connection = (
        ExternalServiceConnection.objects.filter(
            organization=organization,
            provider=ExternalServiceProvider.GOOGLE_ANALYTICS,
        )
        .filter(**({"pk": connection_id} if connection_id is not None else {}))
        .exclude(status=ExternalServiceConnectionStatus.DISCONNECTED)
        .order_by("-updated_at", "-id")
        .first()
    )
    selected_properties = []
    if connection is not None:
        selected_properties = [
            {
                "property_id": selection.property_id,
                "property_display_name": selection.property_display_name,
                "account_id": selection.account_id,
                "account_display_name": selection.account_display_name,
            }
            for selection in GoogleAnalyticsPropertySelection.objects.filter(
                connection=connection,
                **({"property_id__in": property_ids} if property_ids is not None else {"selected": True}),
            ).order_by("property_display_name", "property_id")
        ]
    property_ids = [item["property_id"] for item in selected_properties]
    warnings = []
    if connection is None:
        warnings.append("Google Analytics was selected but no Google Analytics connection is available.")
    elif not property_ids:
        warnings.append("Google Analytics was selected but no property is selected.")
    return {
        "source": "google_analytics",
        "purpose": "selected_web_product_analytics_context",
        "warning": "Google Analytics is deterministic web/product analytics context and is not financial truth.",
        "connection_id": connection.id if connection else None,
        "account_label": connection.account_label if connection else "",
        "selected_property_ids": property_ids,
        "selected_property_count": len(property_ids),
        "selected_properties": selected_properties,
        "last_synced_at": connection.last_synced_at.isoformat() if connection and connection.last_synced_at else None,
        "warnings": warnings,
    }


def build_luma_run_context(
    *,
    organization: Organization,
    target_month: date,
    warnings: Optional[list[str]] = None,
    activity_period=None, connection_id=None,) -> dict:
    """Include event evidence only from the update's represented calendar month."""
    month = _month_start(target_month)
    month_end = _month_end(month)
    local_tz = ZoneInfo(LUMA_EVENT_TIMEZONE)
    from startup_updates.activity_scope import activity_window, monthly_source_period
    month_period = monthly_source_period(month, timezone_name=LUMA_EVENT_TIMEZONE)
    month_start_at, month_end_at = activity_window(month_period)
    selected_window = activity_window(activity_period) or (month_start_at, month_end_at)
    context_start_at = max(month_start_at, selected_window[0])
    context_end_at = min(month_end_at, selected_window[1])
    context_start = context_start_at.astimezone(local_tz).date()
    context_end = (context_end_at - timedelta(microseconds=1)).astimezone(local_tz).date()

    from integrations.services.source_accounts import metric_account_filter
    connection = (
        ExternalServiceConnection.objects.filter(
            organization=organization,
            provider=ExternalServiceProvider.LUMA,
        )
        .filter(**({"pk": connection_id} if connection_id is not None else {}))
        .exclude(status=ExternalServiceConnectionStatus.DISCONNECTED)
        .order_by("-updated_at", "-id")
        .first()
    )
    event_rows = LumaEventSelection.objects.none()
    if connection is not None:
        event_rows = LumaEventSelection.objects.filter(
            connection=connection,
            start_at__gte=context_start_at,
            start_at__lt=context_end_at,
        ).order_by("start_at", "event_name", "event_id")
    events = []
    for row in event_rows:
        local_date = row.start_at.astimezone(local_tz).date() if row.start_at else None
        in_target_month = bool(local_date and month <= local_date <= month_end)
        context_role = "selected_month"
        if local_date and local_date < month:
            context_role = "before_month"
        elif local_date and local_date > month_end:
            context_role = "after_month"
        events.append(
            {
                "event_id": row.event_id,
                "name": row.event_name or row.event_id,
                "url": row.event_url,
                "start_at": row.start_at.isoformat() if row.start_at else None,
                "local_date": local_date.isoformat() if local_date else None,
                "context_role": context_role,
                "counted_in_selected_month_metrics": in_target_month,
                "registration_count": int(row.registration_count or 0),
                "checked_in_count": int(row.checked_in_count or 0),
            }
        )

    metrics = [
        {
            "metric_key": metric.metric_key,
            "label": metric.metric_name or metric.metric_key,
            "value": metric.value_text,
            "unit": metric.unit,
            "summary": metric.summary,
            "event_ids": list(metric.source_record_ids or []),
        }
        for metric in StartupMetricObservation.objects.filter(
            metric_account_filter(organization, ExternalServiceProvider.LUMA, connection.pk if connection else -1),
            organization=organization,
            source_provider=ExternalServiceProvider.LUMA,
            period_month=month,
            run__isnull=True,
        ).order_by("metric_key")
    ]

    return {
        "source": "luma",
        "purpose": "automatic_target_month_event_context",
        "event_selection_mode": "target_month",
        "activity_window_days": (context_end - context_start).days + 1,
        "target_month": month.isoformat(),
        "context_days_each_side": 0,
        "context_start": context_start.isoformat(),
        "context_end": context_end.isoformat(),
        "counting_rule": (
            "Only events within the selected calendar month contribute to this update."
        ),
        "events": events,
        "metrics": metrics,
        "warnings": list(warnings or []),
    }


def build_external_context_for_sources(
    *,
    organization: Organization,
    input_sources: Optional[list[str]],
    start_date: date,
    end_date: date,
    source_warnings: Optional[dict[str, list[str]]] = None,
    manual_document_ids: Optional[list[str]] = None,
    manual_summary: Optional[str] = None,
    slack_connection: Optional[ExternalServiceConnection] = None,
    activity_period=None,
    resource_scope=None,
    connection_pins=None,
) -> dict[str, Any]:
    selected = set(input_sources or [])
    context: dict[str, Any] = {}
    warnings_by_source = source_warnings or {}
    if ExternalServiceProvider.BANK_FEED in selected:
        context["bank_feed"] = build_bank_feed_run_context(connection_id=(connection_pins.get("bank_feed") or 0) if connection_pins is not None else None,
            organization=organization,
            start_date=start_date,
            end_date=end_date,
        )
    if ExternalServiceProvider.XERO in selected:
        xero_context = build_xero_run_context(connection_id=(connection_pins.get("xero") or 0) if connection_pins is not None else None,
            organization=organization,
            start_date=start_date,
            end_date=end_date,
        )
        if warnings_by_source.get(ExternalServiceProvider.XERO):
            xero_context.setdefault("warnings", []).extend(warnings_by_source[ExternalServiceProvider.XERO])
            xero_context["needs_review"] = True
        context["xero"] = xero_context
    if ExternalServiceProvider.SLACK in selected:
        context["slack"] = build_slack_run_context(
            organization=organization,
            connection=slack_connection,
            selected_channel_ids=None,
        )
    if ExternalServiceProvider.LINEAR in selected:
        context["linear"] = build_linear_run_context(
            organization=organization,
            selected_project_ids=(resource_scope or {}).get("linear"),
        )
    if ExternalServiceProvider.NOTION in selected:
        context["notion"] = build_notion_run_context(connection_id=(connection_pins.get("notion") or 0) if connection_pins is not None else None, organization=organization)
    if ExternalServiceProvider.GOOGLE_ANALYTICS in selected:
        context["google_analytics"] = build_google_analytics_run_context(connection_id=(connection_pins.get("google_analytics") or 0) if connection_pins is not None else None, organization=organization, property_ids=(resource_scope or {}).get("google_analytics"))
    if ExternalServiceProvider.LUMA in selected:
        context["luma"] = build_luma_run_context(connection_id=(connection_pins.get("luma") or 0) if connection_pins is not None else None,
            organization=organization,
            target_month=_month_start(end_date),
            warnings=warnings_by_source.get(ExternalServiceProvider.LUMA),
            activity_period=activity_period,
        )
    if MANUAL_DOCUMENTS_SOURCE in selected:
        context[MANUAL_DOCUMENTS_SOURCE] = build_manual_documents_run_context(
            organization=organization,
            document_ids=manual_document_ids,
            summary=manual_summary,
        )
    if warnings_by_source.get("gmail"):
        context["gmail"] = {
            "source_unavailable": True,
            "needs_reconnect": True,
            "warnings": list(warnings_by_source["gmail"]),
        }
    if activity_period:
        for provider, details in context.items():
            if provider != MANUAL_DOCUMENTS_SOURCE and isinstance(details, dict):
                details["source_period"] = dict(activity_period)
                details["scope"] = "selected_month"
                details.pop("activity_window_days", None)
    return context


def _normalize_manual_document_id_list(document_ids: Optional[list[str]]) -> list[str]:
    if not document_ids:
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_id in document_ids:
        value = str(raw_id or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        normalized.append(value)
    return normalized


def _manual_document_context_excerpt(text: str, remaining_chars: int) -> tuple[str, int]:
    limit = min(MAX_MANUAL_DOCUMENT_CONTEXT_CHARS_PER_DOCUMENT, max(remaining_chars, 0))
    if limit <= 0:
        return "", 0
    excerpt = str(text or "").strip()[:limit].strip()
    return excerpt, len(excerpt)


def build_manual_documents_run_context(
    *,
    organization: Organization,
    document_ids: Optional[list[str]],
    summary: Optional[str] = None,
) -> dict[str, Any]:
    normalized_ids = _normalize_manual_document_id_list(document_ids)
    context: dict[str, Any] = {
        "summary": str(summary or "").strip(),
        "documents": [],
        "warnings": [],
    }
    if not normalized_ids:
        if not context["summary"]:
            context["warnings"].append("Manual documents were selected but no uploaded documents or summary were provided.")
        return context

    from django.db.models import Case, When
    def in_selection_order():
        for offset in range(0, len(normalized_ids), 128):
            group = normalized_ids[offset:offset + 128]
            position = Case(*(When(pk=pk, then=index) for index, pk in enumerate(group)))
            rows = StartupManualDocument.objects.filter(organization=organization, pk__in=group).annotate(
                position=position,
            ).order_by("position").iterator(chunk_size=1)
            document = next(rows, None)
            for index, pk in enumerate(group):
                if document is not None and document.position == index:
                    yield pk, document
                    document = next(rows, None)
                else:
                    yield pk, None

    remaining_chars = MAX_MANUAL_DOCUMENT_CONTEXT_CHARS
    for document_id, document in in_selection_order():
        if document is None:
            context["warnings"].append(f"Manual document {document_id} was not found for this startup.")
            continue

        text_excerpt = ""
        excerpt_chars = 0
        if document.extraction_status == "processed" and document.extracted_text.strip():
            text_excerpt, excerpt_chars = _manual_document_context_excerpt(document.extracted_text, remaining_chars)
            remaining_chars -= excerpt_chars
        else:
            context["warnings"].append(
                f"{document.original_filename} could not be used as extracted text "
                f"({document.extraction_status or 'unknown'})."
            )

        context["documents"].append(
            {
                "id": str(document.id),
                "filename": document.original_filename,
                "content_type": document.content_type,
                "file_size_bytes": document.file_size_bytes,
                "extraction_status": document.extraction_status,
                "parse_notes": document.parse_notes,
                "text_size_chars": document.text_size_chars,
                "text_excerpt": text_excerpt,
                "text_excerpt_chars": excerpt_chars,
                "uploaded_at": document.created_at.isoformat() if document.created_at else None,
            }
        )

    if remaining_chars <= 0:
        context["warnings"].append("Manual document context was truncated before being sent to the draft generator.")
    return context


def refresh_startup_update_run_source_context(
    *,
    run: ContentFactoryRun,
    organization: Organization,
    input_sources: Optional[list[str]],
    start_date: date,
    end_date: date,
    source_warnings: Optional[dict[str, list[str]]] = None,
    manual_document_ids: Optional[list[str]] = None,
    manual_summary: Optional[str] = None,
    _slack_authority_locked: bool = False,
    execution_token=None,
) -> ContentFactoryRun:
    from integrations.services.source_accounts import connection_for_run
    run_request = dict(run.run_request or {})
    pins = run_request.get("source_connection_pins")
    selected_input_sources = normalize_startup_update_input_sources(input_sources)
    if (
        ExternalServiceProvider.SLACK in set(selected_input_sources)
        and not _slack_authority_locked
    ):
        binding = (
            UserStartupBinding.objects.filter(
                pk=run_request.get("binding_id"),
                organization=organization,
            ).first()
        )
        if binding is None:
            from integrations.services.external_connectors import ConnectorOAuthError

            raise ConnectorOAuthError(
                "The startup-update binding for this Slack source is no longer available."
            )
        # Keep the canonical user -> all grants -> connection -> run locks
        # until every mixed-source context/output write below commits. A
        # nested atomic block in the pin helper is only a savepoint here,
        # so DELETE either wins before refresh begins or waits and then
        # erases everything this refresh published.
        with transaction.atomic():
            run = pin_startup_update_run_slack_authority(
                run=run,
                organization=organization,
                binding=binding,
            )
            return refresh_startup_update_run_source_context(
                run=run,
                organization=organization,
                input_sources=selected_input_sources,
                start_date=start_date,
                end_date=end_date,
                source_warnings=source_warnings,
                manual_document_ids=manual_document_ids,
                manual_summary=manual_summary,
                _slack_authority_locked=True,
                execution_token=execution_token,
            )
    reconcile_startup_update_run_source_steps(run=run, input_sources=selected_input_sources)
    if selected_input_sources:
        run_request["input_sources"] = list(selected_input_sources)
    if MANUAL_DOCUMENTS_SOURCE in set(selected_input_sources):
        document_ids = (
            _normalize_manual_document_id_list(manual_document_ids)
            if manual_document_ids is not None
            else _normalize_manual_document_id_list(run_request.get("manual_document_ids"))
        )
        summary = str(
            manual_summary
            if manual_summary is not None
            else run_request.get("manual_summary") or ""
        ).strip()
        run_request["manual_document_ids"] = document_ids
        run_request["manual_summary"] = summary
    else:
        run_request.pop("manual_document_ids", None)
        run_request.pop("manual_summary", None)
    if ExternalServiceProvider.SLACK in set(selected_input_sources):
        # The exact authority was pinned above under the connector lock. Keep
        # this field present even when no credential currently exists so the
        # run remains explicitly source-unavailable rather than inheriting
        # organization-wide channel state.
        run_request.setdefault("slack_channel_ids", [])
    if ExternalServiceProvider.LINEAR in set(selected_input_sources):
        run_request["linear_project_ids"] = [
            selection.linear_project_id
            for selection in LinearProjectSelection.objects.filter(
                organization=organization,
                selected=True,
                **({"connection_id": pins.get("linear") or 0} if pins is not None else {}),
            ).exclude(connection__status=ExternalServiceConnectionStatus.DISCONNECTED)
        ]
    if "automatic_source_scope" in run_request and ExternalServiceProvider.LINEAR in set(selected_input_sources):
        run_request["linear_project_ids"] = run_request["automatic_source_scope"].get("linear", [])
    if ExternalServiceProvider.NOTION in set(selected_input_sources):
        binding = (
            UserStartupBinding.objects.select_related("user")
            .filter(id=run_request.get("binding_id"), organization=organization)
            .first()
            or organization.user_startup_bindings.select_related("user").first()
        )
        notion_connection = (
            connection_for_run(run, binding.user, organization, ExternalServiceProvider.NOTION)
            if binding is not None
            else None
        )
        if notion_connection is not None:
            if notion_connection.organization_id != organization.id:
                notion_connection.organization = organization
                notion_connection.save(update_fields=["organization", "updated_at"])
            run_request["notion_connection_id"] = notion_connection.id
    if ExternalServiceProvider.GOOGLE_ANALYTICS in set(selected_input_sources):
        binding = (
            UserStartupBinding.objects.select_related("user")
            .filter(id=run_request.get("binding_id"), organization=organization)
            .first()
            or organization.user_startup_bindings.select_related("user").first()
        )
        ga_connection = (
            connection_for_run(run, binding.user, organization, ExternalServiceProvider.GOOGLE_ANALYTICS)
            if binding is not None
            else None
        )
        if ga_connection is not None:
            if ga_connection.organization_id != organization.id:
                ga_connection.organization = organization
                ga_connection.save(update_fields=["organization", "updated_at"])
            run_request["google_analytics_connection_id"] = ga_connection.id
            run_request["google_analytics_property_ids"] = [
                selection.property_id
                for selection in GoogleAnalyticsPropertySelection.objects.filter(
                    connection=ga_connection,
                    selected=True,
                ).order_by("property_display_name", "property_id")
            ]
            if "automatic_source_scope" in run_request:
                run_request["google_analytics_property_ids"] = run_request["automatic_source_scope"].get("google_analytics", [])
    external_context = build_external_context_for_sources(
        organization=organization,
        input_sources=selected_input_sources,
        start_date=start_date,
        end_date=end_date,
        source_warnings=source_warnings,
        manual_document_ids=run_request.get("manual_document_ids"),
        manual_summary=run_request.get("manual_summary"),
        slack_connection=None,
        activity_period=run_request.get("narrative_period"),
        resource_scope=run_request.get("automatic_source_scope"),
        connection_pins=run_request.get("source_connection_pins"),
    )
    if ExternalServiceProvider.XERO in set(selected_input_sources or []):
        xero_metrics = publish_xero_metric_observations(
            organization=organization,
            run=run,
            start_date=start_date,
            end_date=end_date,
        )
        external_context.setdefault("xero", {}).setdefault("warnings", []).extend(xero_metrics.get("warnings", []))
        external_context.setdefault("xero", {})["published_metrics"] = xero_metrics
        if xero_metrics.get("needs_review"):
            external_context.setdefault("xero", {})["needs_review"] = True
        target_month = get_startup_update_run_target_month(run) or _month_start(end_date)
        financial_snapshot = build_monthly_financial_snapshot(
            organization=organization,
            target_month=target_month,
            as_of_date=end_date,
            connection_pins=run_request.get("source_connection_pins"),
        )
        if financial_snapshot:
            external_context["financial_snapshot"] = financial_snapshot
            run_request["presentation_mode"] = "financial_charts_concise"
    if external_context:
        run_request["external_context"] = external_context
    with transaction.atomic():
        locked_run = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        from startup_updates.execution import validate_execution
        validate_execution(locked_run, execution_token)
        if ExternalServiceProvider.SLACK in set(selected_input_sources):
            # Never restore Slack metadata from the stale object passed to this
            # refresh. DELETE may have scrubbed it while non-Slack context was
            # being rebuilt. Merge only the current locked row's Slack fields.
            current_request = dict(locked_run.run_request or {})
            current_external_context = dict(
                current_request.get("external_context") or {}
            )
            current_slack_context = current_external_context.get("slack")
            run_request["slack_channel_ids"] = list(
                current_request.get("slack_channel_ids") or []
            )
            if isinstance(current_slack_context, dict):
                external_context["slack"] = current_slack_context
            run_request["external_context"] = external_context
        locked_run.run_request = run_request
        locked_run.save(update_fields=["run_request", "updated_at"])
    run.run_request = locked_run.run_request
    run.updated_at = locked_run.updated_at
    return run


def _serialize_datetime(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _get_run_result_payload(run: ContentFactoryRun) -> dict:
    payload = run.result or {}
    return payload if isinstance(payload, dict) else {}


def _set_run_result_payload(run: ContentFactoryRun, payload: dict) -> None:
    run.result = dict(payload or {})


def _get_run_meta(run: ContentFactoryRun) -> dict:
    meta = _get_run_result_payload(run).get(VALLEY_META_KEY) or {}
    return meta if isinstance(meta, dict) else {}


def _set_run_meta(run: ContentFactoryRun, meta: dict) -> None:
    payload = dict(_get_run_result_payload(run))
    payload[VALLEY_META_KEY] = dict(meta or {})
    _set_run_result_payload(run, payload)


def record_valley_dispatch_result(run: ContentFactoryRun, dispatch_result: ValleyHarnessResult | object) -> None:
    # Never save the caller's stale in-memory result. Slack disconnect clears
    # and cancels pinned runs under this same row lock; a dispatch response that
    # resumes afterwards must not resurrect pre-disconnect source content.
    with transaction.atomic():
        locked_run = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        if locked_run.status == ContentFactoryRunStatus.CANCELLED:
            run.status = locked_run.status
            run.result = locked_run.result
            return
        meta = _get_run_meta(locked_run)
        meta["last_dispatch_attempt_at"] = timezone.now().isoformat()
        raw_status_code = getattr(dispatch_result, "status_code", None)
        status_code = raw_status_code if isinstance(raw_status_code, int) else None
        if bool(dispatch_result):
            payload = getattr(dispatch_result, "payload", None)
            response_payload = payload if isinstance(payload, dict) else {}
            meta["dispatch_status"] = "queued"
            meta["last_dispatch_job_id"] = response_payload.get("job_id") or ""
            meta["last_dispatch_error"] = ""
            meta["last_dispatch_error_kind"] = ""
            meta["last_dispatch_status_code"] = status_code
        else:
            meta["dispatch_status"] = "failed"
            meta["last_dispatch_error"] = str(
                getattr(dispatch_result, "detail", "") or "Valley dispatch failed."
            )[:300]
            meta["last_dispatch_error_kind"] = str(
                getattr(dispatch_result, "failure_kind", "") or "unknown"
            )
            meta["last_dispatch_status_code"] = status_code
        _set_run_meta(locked_run, meta)
        locked_run.save(update_fields=["result", "updated_at"])
        run.result = locked_run.result
        run.updated_at = locked_run.updated_at


def get_startup_update_run_cancel_backups(run: ContentFactoryRun) -> dict:
    backups = _get_run_result_payload(run).get(RUN_CANCEL_BACKUPS_KEY) or {}
    if not isinstance(backups, dict):
        backups = {}
    return {
        "drafts": dict(backups.get("drafts") or {}),
        "events": dict(backups.get("events") or {}),
        "metrics": dict(backups.get("metrics") or {}),
    }


def set_startup_update_run_cancel_backups(run: ContentFactoryRun, backups: dict) -> None:
    payload = dict(_get_run_result_payload(run))
    payload[RUN_CANCEL_BACKUPS_KEY] = {
        "drafts": dict((backups or {}).get("drafts") or {}),
        "events": dict((backups or {}).get("events") or {}),
        "metrics": dict((backups or {}).get("metrics") or {}),
    }
    _set_run_result_payload(run, payload)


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
        "observed_at": _serialize_datetime(metric.observed_at),
        "period_month": metric.period_month.isoformat(),
        "confidence": metric.confidence,
        "evidence_message_ids": metric.evidence_message_ids or [],
        "evidence_attachment_ids": metric.evidence_attachment_ids or [],
        "source_provider": metric.source_provider or "",
        "source_record_ids": metric.source_record_ids or [],
        "source_metadata": metric.source_metadata or {},
        "summary": metric.summary or "",
    }


def _message_haystack(artifact: GmailMessageArtifact, *, own_domains: Optional[list[str]] = None) -> str:
    """Searchable text for one message, excluding the founder's own addresses.

    The recipient of nearly every message in a founder's mailbox is the founder
    at the company domain, so leaving the recipient list in would make
    `company_aliases` and `domain_aliases` match the entire inbox. Only the
    counterparty's addresses carry information about who a message involves.
    """
    own_domains = [domain for domain in (own_domains or []) if domain]

    def _counterparty_only(values: Iterable[str]) -> str:
        return " ".join(value for value in (values or []) if _address_domain(value) not in own_domains)

    return " ".join(
        [
            getattr(artifact, "subject", "") or "",
            getattr(artifact, "snippet", "") or "",
            getattr(artifact, "cleaned_text", "") or "",
            getattr(artifact, "from_address", "") or "",
            _counterparty_only(getattr(artifact, "to_addresses", [])),
            _counterparty_only(getattr(artifact, "cc_addresses", [])),
            _counterparty_only(getattr(artifact, "bcc_addresses", [])),
            _counterparty_only(getattr(artifact, "reply_to_addresses", [])),
        ]
    ).lower()


def _address_domain(value: str) -> str:
    raw = str(value or "")
    if "@" not in raw:
        return ""
    return normalize_domain(raw.split("@")[-1])


def _participant_domains(artifact: GmailMessageArtifact) -> list[str]:
    participant_values = [getattr(artifact, "from_address", "") or ""]
    participant_values.extend(getattr(artifact, "to_addresses", []) or [])
    participant_values.extend(getattr(artifact, "cc_addresses", []) or [])
    participant_values.extend(getattr(artifact, "bcc_addresses", []) or [])
    participant_values.extend(getattr(artifact, "reply_to_addresses", []) or [])

    participant_domains = []
    for value in participant_values:
        if "@" not in value:
            continue
        participant_domains.append(normalize_domain(value.split("@")[-1]))
    return participant_domains


def _counterparty_domains(artifact: GmailMessageArtifact, *, own_domains: list[str]) -> list[str]:
    """Participant domains with the company's own domains removed."""
    return [domain for domain in _participant_domains(artifact) if domain and domain not in own_domains]


def _is_internal_sender(artifact: GmailMessageArtifact, *, own_domains: list[str]) -> bool:
    """True when the message was sent from the company's own domain.

    This is the only way the company domain carries signal. Its presence among
    the recipients just means the mailbox owner received the message, which is
    true of everything in the mailbox.
    """
    sender_domain = _address_domain(getattr(artifact, "from_address", "") or "")
    return bool(sender_domain) and sender_domain in own_domains


def _normalize_sender_localpart(value: str) -> str:
    localpart = str(value or "").split("@", 1)[0].lower()
    return "".join(char for char in localpart if char.isalnum())


def _header_values(artifact: GmailMessageArtifact) -> dict[str, str]:
    raw = getattr(artifact, "header_values", {}) or {}
    values = {}
    for key, value in raw.items():
        normalized_key = str(key or "").strip().lower()
        if normalized_key:
            values[normalized_key] = str(value or "").strip()
    return values


def _profile_signal_lists(profile: StartupProfile) -> dict[str, list[str]]:
    return {
        "domain_aliases": [normalize_domain(item) for item in (profile.domain_aliases or [])],
        "company_aliases": [item.lower() for item in (profile.company_aliases or [])],
        "founder_names": [item.lower() for item in (profile.founder_names or [])],
        "team_names": [item.lower() for item in (profile.team_names or [])],
        "investor_domains": [normalize_domain(item) for item in (profile.investor_domains or [])],
        "investor_names": [item.lower() for item in (profile.investor_names or [])],
        "customer_domains": [normalize_domain(item) for item in (profile.customer_domains or [])],
        "customer_names": [item.lower() for item in (profile.customer_names or [])],
        "prospect_domains": [normalize_domain(item) for item in (profile.prospect_domains or [])],
        "prospect_names": [item.lower() for item in (profile.prospect_names or [])],
        "competitor_domains": [normalize_domain(item) for item in (profile.competitor_domains or [])],
        "competitor_names": [item.lower() for item in (profile.competitor_names or [])],
        "positive_keywords": [item.lower() for item in (profile.positive_keywords or [])],
        "negative_keywords": [item.lower() for item in (profile.negative_keywords or [])],
    }


def _allowlist_override_reasons(
    *,
    haystack: str,
    counterparty_domains: list[str],
    internal_sender: bool,
    profile_signals: dict[str, list[str]],
) -> list[str]:
    reasons = []
    if _match_any(profile_signals["company_aliases"] + profile_signals["positive_keywords"], haystack):
        reasons.append("allowlist_company_alias_or_positive_keyword")
    if _match_any(profile_signals["founder_names"] + profile_signals["team_names"], haystack):
        reasons.append("allowlist_founder_or_team_name")
    if _match_any(profile_signals["investor_names"], haystack):
        reasons.append("allowlist_investor_name")
    if _match_any(profile_signals["customer_names"] + profile_signals["prospect_names"], haystack):
        reasons.append("allowlist_customer_or_prospect_name")
    if _match_any(HIGH_SIGNAL_TERMS, haystack):
        reasons.append("allowlist_high_signal_term")
    if internal_sender:
        reasons.append("allowlist_company_domain")
    if any(domain and domain in counterparty_domains for domain in profile_signals["investor_domains"]):
        reasons.append("allowlist_investor_domain")
    if any(domain and domain in counterparty_domains for domain in profile_signals["customer_domains"] + profile_signals["prospect_domains"]):
        reasons.append("allowlist_customer_or_prospect_domain")
    return _uniq(reasons)


def _hard_irrelevant_reasons(artifact: GmailMessageArtifact, *, haystack: str) -> list[str]:
    reasons = []
    header_values = _header_values(artifact)
    label_ids = {str(item or "").strip().upper() for item in (getattr(artifact, "label_ids", []) or [])}

    if HARD_IRRELEVANT_GMAIL_LABELS.intersection(label_ids):
        reasons.append("hard_filtered_gmail_category")

    if header_values.get("list-id") or header_values.get("list-unsubscribe"):
        reasons.append("hard_filtered_bulk_header")

    precedence = header_values.get("precedence", "").lower()
    if precedence in HARD_IRRELEVANT_PRECEDENCE_VALUES:
        reasons.append("hard_filtered_bulk_header")

    auto_submitted = header_values.get("auto-submitted", "").lower()
    if auto_submitted and auto_submitted != "no":
        reasons.append("hard_filtered_auto_submitted")

    if _normalize_sender_localpart(getattr(artifact, "from_address", "") or "") in {
        "".join(char for char in item if char.isalnum()) for item in HARD_IRRELEVANT_SENDER_LOCALPARTS
    }:
        reasons.append("hard_filtered_no_reply_sender")

    if _match_any(HARD_IRRELEVANT_TEXT_PATTERNS, haystack):
        reasons.append("hard_filtered_low_signal_pattern")

    return _uniq(reasons)


def seed_startup_profile(profile: StartupProfile) -> StartupProfile:
    org = profile.organization
    config = getattr(org, "content_config", None)
    competitor_names, competitor_domains = _competitor_name_domain_lists(getattr(org, "competitors", []) or [])

    company_aliases = list(profile.company_aliases or [])
    if not company_aliases:
        company_aliases = _uniq([org.name, getattr(config, "brand_name", "") if config else ""])

    domain_aliases = list(profile.domain_aliases or [])
    if not domain_aliases:
        domain_aliases = _uniq([org.domain])

    positive_keywords = list(profile.positive_keywords or [])
    if not positive_keywords:
        positive_keywords = _uniq(
            list(getattr(org, "seed_keywords", []) or [])
            + company_aliases
            + list(profile.product_names or [])
        )

    fields_to_update = []
    defaults = {
        "company_aliases": company_aliases,
        "domain_aliases": domain_aliases,
        "competitor_names": list(profile.competitor_names or []) or competitor_names,
        "competitor_domains": list(profile.competitor_domains or []) or competitor_domains,
        "positive_keywords": positive_keywords,
    }
    for field_name, value in defaults.items():
        if getattr(profile, field_name) != value:
            setattr(profile, field_name, value)
            fields_to_update.append(field_name)

    if not profile.notes and config and getattr(config, "company_context", ""):
        profile.notes = str(config.company_context or "")
        fields_to_update.append("notes")

    if fields_to_update:
        fields_to_update.append("updated_at")
        profile.save(update_fields=fields_to_update)

    return profile


def sync_startup_profile_from_company(
    *,
    startup_profile: StartupProfile,
    organization: Organization,
    company,
    user,
) -> StartupProfile:
    startup_profile = seed_startup_profile(startup_profile)
    config = getattr(organization, "content_config", None)

    company_name = str(getattr(company, "name", "") or "").strip()
    if company_name and organization.name != company_name:
        organization.name = company_name
        organization.save(update_fields=["name"])

    founder_name = str(getattr(user, "full_name", "") or "").strip()
    competitor_names, competitor_domains = _competitor_name_domain_lists(
        getattr(organization, "competitors", []) or []
    )
    seed_keywords = list(getattr(organization, "seed_keywords", []) or [])

    update_fields = []
    merged_values = {
        "company_aliases": _uniq(
            [
                *(startup_profile.company_aliases or []),
                company_name,
                organization.name,
                getattr(config, "brand_name", "") if config else "",
            ]
        ),
        "domain_aliases": _uniq(
            [
                *(startup_profile.domain_aliases or []),
                organization.domain,
                normalize_domain(getattr(company, "domain", "") or ""),
            ]
        ),
        "founder_names": _uniq([*(startup_profile.founder_names or []), founder_name]),
        "team_names": _uniq([*(startup_profile.team_names or []), founder_name]),
        "competitor_names": _uniq([*(startup_profile.competitor_names or []), *competitor_names]),
        "competitor_domains": _uniq([*(startup_profile.competitor_domains or []), *competitor_domains]),
        "positive_keywords": _uniq(
            [
                *(startup_profile.positive_keywords or []),
                *seed_keywords,
                company_name,
                organization.name,
                getattr(config, "brand_name", "") if config else "",
                *(startup_profile.product_names or []),
            ]
        ),
    }

    for field_name, value in merged_values.items():
        if getattr(startup_profile, field_name) != value:
            setattr(startup_profile, field_name, value)
            update_fields.append(field_name)

    merged_notes = _append_note(
        startup_profile.notes,
        getattr(config, "company_context", "") if config else "",
    )
    if startup_profile.notes != merged_notes:
        startup_profile.notes = merged_notes
        update_fields.append("notes")

    if update_fields:
        update_fields.append("updated_at")
        startup_profile.save(update_fields=update_fields)

    return startup_profile


def build_startup_context_snapshot(
    *,
    organization: Organization,
    profile: StartupProfile,
) -> dict:
    return {
        "organization_id": organization.id,
        "domain": organization.domain,
        "company_name": organization.name,
        "short_description": profile.short_description,
        "problem_solved": profile.problem_solved,
        "target_audience": profile.target_audience,
        "company_aliases": list(profile.company_aliases or []),
        "domain_aliases": list(profile.domain_aliases or []),
        "product_names": list(profile.product_names or []),
        "founder_names": list(profile.founder_names or []),
        "team_names": list(profile.team_names or []),
        "investor_names": list(profile.investor_names or []),
        "investor_domains": list(profile.investor_domains or []),
        "competitor_names": list(profile.competitor_names or []),
        "competitor_domains": list(profile.competitor_domains or []),
        "customer_names": list(profile.customer_names or []),
        "customer_domains": list(profile.customer_domains or []),
        "prospect_names": list(profile.prospect_names or []),
        "prospect_domains": list(profile.prospect_domains or []),
        "positive_keywords": list(profile.positive_keywords or []),
        "negative_keywords": list(profile.negative_keywords or []),
        "kpi_definitions": list(profile.kpi_definitions or []),
        "default_currency": profile.default_currency,
        "notes": profile.notes,
        "stage": profile.stage,
        "organization_kind": profile.organization_kind,
    }


def resolve_or_create_profile(*, domain: str) -> tuple[Organization, StartupProfile]:
    normalized_domain = normalize_domain(domain)
    organization, _ = Organization.objects.get_or_create(
        domain=normalized_domain,
        defaults={"name": normalized_domain},
    )
    profile, _ = StartupProfile.objects.get_or_create(organization=organization)
    profile = seed_startup_profile(profile)
    return organization, profile


def bind_user_to_startup(*, user, organization: Organization, google_connection=None, role: str = "", is_default_for_gmail: bool = True) -> UserStartupBinding:
    with transaction.atomic():
        if is_default_for_gmail:
            UserStartupBinding.objects.filter(user=user, is_default_for_gmail=True).exclude(
                organization=organization
            ).update(is_default_for_gmail=False)

        binding, _ = UserStartupBinding.objects.update_or_create(
            user=user,
            organization=organization,
            defaults={
                "google_connection": google_connection,
                "role": role or "",
                "is_default_for_gmail": bool(is_default_for_gmail),
            },
        )
    return binding


def get_default_binding_for_domain(*, user, domain: str) -> Optional[UserStartupBinding]:
    normalized_domain = normalize_domain(domain)
    return (
        UserStartupBinding.objects.select_related("organization", "google_connection")
        .filter(user=user, organization__domain=normalized_domain)
        .first()
    )


def get_default_gmail_binding(*, user) -> Optional[UserStartupBinding]:
    bindings = UserStartupBinding.objects.select_related("organization", "google_connection").filter(user=user)
    default_binding = bindings.filter(is_default_for_gmail=True).order_by("-updated_at").first()
    if default_binding is not None:
        return default_binding

    candidates = list(bindings.order_by("-updated_at")[:2])
    if len(candidates) == 1:
        return candidates[0]
    return None


def get_startup_update_run_google_connection_id(run: ContentFactoryRun) -> Optional[int]:
    return _connection_id_value((run.run_request or {}).get("google_connection_id"))


def _connection_id_value(value) -> Optional[int]:
    if value in ("", None):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def pin_startup_update_run_connection(run: ContentFactoryRun, google_connection_id: Optional[int]) -> Optional[int]:
    if google_connection_id is None:
        return None
    current_id = get_startup_update_run_google_connection_id(run)
    if current_id == int(google_connection_id):
        return current_id

    run_request = dict(run.run_request or {})
    run_request["google_connection_id"] = int(google_connection_id)
    run.run_request = run_request
    run.save(update_fields=["run_request", "updated_at"])
    return int(google_connection_id)


def _startup_update_runs(organization: Organization):
    return ContentFactoryRun.objects.filter(
        workflow=STARTUP_UPDATE_WORKFLOW, domain=organization.domain,
    ).order_by("-updated_at", "-pk")


def _iter_startup_update_runs(*, organization: Organization, statuses: Iterable[str]):
    # Match legacy requests without transferring source data. The selected ORM
    # instance can still load its full request when a writer actually needs it.
    scope_fields = RunJSONProjection("run_request", {key: (key,) for key in (
        "target_month", "current_month", "draft_months", "input_sources", "google_connection_id", "pulse_queue",
    )})
    runs = _startup_update_runs(organization).filter(status__in=statuses).only(
        "run_id", "workflow", "domain", "organization_id", "status", "updated_at",
    ).annotate(
        needs_review=Case(
            When(status=ContentFactoryRunStatus.BLOCKED, then=F("result__review_required")),
            output_field=JSONField(),
        ),
    )
    for run in scope_fields.annotate(runs).iterator(chunk_size=128):
        scope = SimpleNamespace(run_request=scope_fields.read(run))
        yield run, scope, bool(run.needs_review)


def settle_review_required_run(run: ContentFactoryRun, *, review_required=None) -> bool:
    """Close a run whose saved draft only waits for the founder's factual review.

    Older workers left such runs "blocked", which counts as open and stopped
    the founder from drafting another update. The draft itself stays saved and
    marked for review; only the run is finished.
    """
    if (run.workflow == STARTUP_UPDATE_WORKFLOW and run.status == ContentFactoryRunStatus.BLOCKED
            and ((run.result or {}).get("review_required") if review_required is None else review_required)):
        run.status = ContentFactoryRunStatus.COMPLETED
        run.resume_available = False
        run.error = ""
        run.save(update_fields=["status", "resume_available", "error", "updated_at"])
        return True
    return False


def get_open_startup_update_run(
    *,
    organization: Organization,
    google_connection_id: Optional[int] = None,
    target_month: Optional[date] = None,
    input_sources: Optional[list[str]] = None,
) -> Optional[ContentFactoryRun]:
    from startup_updates.run_queue import is_held

    target = _month_start(target_month) if target_month is not None else None
    match = None
    legacy = None
    for run, scope, needs_review in _iter_startup_update_runs(organization=organization, statuses=OPEN_RUN_STATUSES):
        # Settle all legacy review-only runs, even after finding an active match.
        if is_held(scope) or settle_review_required_run(run, review_required=needs_review) or match is not None:
            continue
        if target is not None and not startup_update_run_matches_target_month(scope, target):
            continue
        if not startup_update_run_matches_input_sources(scope, input_sources, google_connection_id=google_connection_id):
            continue
        connection = get_startup_update_run_google_connection_id(scope)
        if google_connection_id is None or connection == google_connection_id:
            match = run
        elif connection is None and legacy is None:
            legacy = run
    return match or legacy


def get_latest_startup_update_run(
    *,
    organization: Organization,
    google_connection_id: Optional[int] = None,
) -> Optional[ContentFactoryRun]:
    runs = _startup_update_runs(organization)
    if google_connection_id is None:
        return runs.only("pk").first()

    # Older rows may store the ID as a string, or have no usable ID at all.
    # Scan only the key and pin. Only the selected run should ever load evidence.
    legacy = None
    for pk, value in runs.values_list("pk", "run_request__google_connection_id").iterator(chunk_size=128):
        connection = _connection_id_value(value)
        if connection == google_connection_id:
            return runs.only("pk").filter(pk=pk).first()
        if connection is None and legacy is None:
            legacy = pk
    return runs.only("pk").filter(pk=legacy).first() if legacy is not None else None


def supersede_conflicting_startup_update_runs(
    *,
    organization: Organization,
    google_connection_id: Optional[int],
    keep_run_id: Optional[str] = None,
    error_message: str = SUPERSEDED_GMAIL_CONNECTION_ERROR,
) -> int:
    if google_connection_id is None:
        return 0

    updated = 0
    for run, scope, _ in _iter_startup_update_runs(organization=organization, statuses=OPEN_RUN_STATUSES):
        if keep_run_id and run.run_id == keep_run_id:
            continue

        run_google_connection_id = get_startup_update_run_google_connection_id(scope)
        if run_google_connection_id in (None, google_connection_id):
            continue

        run.status = ContentFactoryRunStatus.FAILED
        run.error = error_message
        run.resume_available = False
        run.save(update_fields=["status", "error", "resume_available", "updated_at"])
        updated += 1

    return updated


def create_startup_update_run(
    *,
    organization: Organization,
    binding: UserStartupBinding,
    window_months: int = DEFAULT_BACKFILL_MONTHS,
    input_sources: Optional[list[str]] = None,
    source_warnings: Optional[dict[str, list[str]]] = None,
    target_month: Optional[Union[str, date, datetime]] = None,
    manual_document_ids: Optional[list[str]] = None,
    manual_summary: Optional[str] = None,
    force_regenerate: bool = False,
    update_draft=None,
    narrative_period=None,
    automatic_source_scope=False,
    audience_visibility=None,
    cover_image=None,
    financial_history_selection=None,
    startup_overview: Optional[str] = None,
) -> ContentFactoryRun:
    from startup_updates.cover_images import normalize_cover_image
    from startup_updates.financial_history import validate_selection
    if financial_history_selection is not None:
        financial_history_selection = validate_selection(financial_history_selection)
    requested_audience = normalize_audience_visibility(audience_visibility)
    if requested_audience not in (["just_me"], ["community"], ["public"]):
        raise ValueError("Choose private, community, or public visibility.")
    from startup_updates.preflight import selected_sources
    input_sources = selected_sources(input_sources if input_sources is not None else ["gmail"],
        manual=bool(manual_document_ids or str(manual_summary or "").strip()))
    now = timezone.now()
    profile = getattr(organization, "startup_profile", None)
    reporting_timezone = profile.reporting_timezone if profile else "UTC"
    windows = build_startup_update_target_windows(target_month, reference=now, timezone_name=reporting_timezone)
    from startup_updates.activity_scope import monthly_source_period
    # Repeated generation includes the whole represented month, including earlier
    # source activity. A later edit never widens into the regeneration month.
    narrative_period = narrative_period or monthly_source_period(
        windows["target_month"], timezone_name=reporting_timezone, as_of=now,
    )
    selected_target_month = windows["target_month"]
    selected_input_sources = normalize_startup_update_input_sources(input_sources)
    from integrations.services.external_connectors import google_connection_for_org

    google_connection = google_connection_for_binding(binding)
    selected_source_set = set(selected_input_sources)
    google_connection_id = google_connection.id if google_connection else None
    step_order = build_startup_update_step_order(selected_input_sources)

    existing = get_open_startup_update_run(
        organization=organization,
        google_connection_id=google_connection_id,
        target_month=selected_target_month,
        input_sources=selected_input_sources,
    )
    if existing and str((existing.run_request or {}).get("update_id") or "") != str(update_draft.pk if update_draft else ""):
        from startup_updates.revisions import RevisionConflict
        raise RevisionConflict("Another update is being drafted. Finish or cancel that run first.")
    if existing:
        from startup_updates.activity_scope import run_uses_month_scope
        if not run_uses_month_scope(existing.run_request or {}):
            from startup_updates.revisions import RevisionConflict
            raise RevisionConflict("This run used an older source range. Cancel it and draft this month again.")
    if existing and startup_overview is not None and (existing.run_request or {}).get("startup_overview") != startup_overview:
        from startup_updates.revisions import RevisionConflict
        raise RevisionConflict("This run uses a different startup overview. Finish or cancel it before generating again.")
    if existing:
        from startup_updates.revisions import RevisionConflict
        original = existing.run_request or {}
        if (set(original.get("input_sources", [])) != set(selected_input_sources)
                or str(original.get("binding_id")) != str(binding.pk)
                or original.get("manual_summary", "") != str(manual_summary or "").strip()
                or sorted(original.get("manual_document_ids", [])) != sorted(_normalize_manual_document_id_list(manual_document_ids))
                or original.get("audience_visibility", ["just_me"]) != requested_audience
                or (financial_history_selection is not None and original.get("financial_history_selection") != financial_history_selection)):
            raise RevisionConflict("Generation inputs changed. Finish or cancel the current run first.")
        return existing

    backfill_start = windows["narrative_start"]
    backfill_end = windows["narrative_end"]
    current_month = selected_target_month
    months = [selected_target_month]
    financial_start_date = windows["financial_start_date"]
    profile = getattr(organization, "startup_profile", None)
    startup_context = (
        build_startup_context_snapshot(organization=organization, profile=profile)
        if profile is not None
        else {}
    )
    supersede_conflicting_startup_update_runs(
        organization=organization,
        google_connection_id=google_connection_id,
    )
    run_request = {
        "organization_id": organization.id,
        "reporting_timezone": reporting_timezone,
        "reporting_contract_version": 1,
        "reporting_config": {"currency": profile.default_currency if profile else "USD",
            "timezone": reporting_timezone, "kpi_definitions": copy.deepcopy(profile.kpi_definitions) if profile else [],
            "config_version": profile.reporting_config_version if profile else 1},
        "source_preflight_version": 1,
        "source_receipt_storage_version": 2,
        "audience_visibility": requested_audience,
        "cover_image": normalize_cover_image(cover_image),
        "startup_profile_id": profile.id if profile else None,
        "binding_id": binding.id,
        "google_connection_id": google_connection.id if google_connection else None,
        "window_months": int(window_months),
        "classification_batch_size": DEFAULT_CLASSIFICATION_BATCH_SIZE,
        "attachment_bytes_limit": DEFAULT_ATTACHMENT_BYTES_LIMIT,
        "max_source_threads": DEFAULT_MAX_SOURCE_THREADS,
        "target_month": current_month.isoformat(),
        "draft_months": [item.isoformat() for item in months],
        "current_month": current_month.isoformat(),
        "backfill_window_start": narrative_period["start"],
        "backfill_window_end": (parse_datetime(narrative_period["end"]) - timedelta(microseconds=1)).isoformat(),
        "narrative_period": narrative_period,
        "source_period_contract": "calendar_month_v1",
        "gmail_message_storage_version": 1,
        "startup_context": startup_context,
    }
    if financial_history_selection is not None:
        run_request["financial_history_selection"] = financial_history_selection
    if startup_overview is not None:
        run_request["startup_overview"] = startup_overview
        startup_context["startup_overview"] = startup_overview
    if automatic_source_scope:
        from startup_updates.activity_scope import discover_activity_resources
        run_request["automatic_source_scope"] = {}
        run_request["automatic_source_scope_requested"] = True
    if update_draft:
        run_request["update_id"] = update_draft.pk
        run_request["creation_key"] = str(update_draft.creation_key) if update_draft.creation_key else None
        run_request["update_date"] = update_draft.update_date.isoformat() if update_draft.update_date else None
        run_request["base_revision"] = update_draft.current_revision_id
        run_request["narrative_period"] = narrative_period
        run_request["backfill_window_start"] = narrative_period["start"]
        # Connector windows historically include the final instant.
        run_request["backfill_window_end"] = (parse_datetime(narrative_period["end"]) - timedelta(microseconds=1)).isoformat()
        run_request["financial_cutoff"] = windows["narrative_end"].isoformat()
    from integrations.models import ExternalServiceConnection
    pins = {provider: getattr(latest_external_connection_for_startup(user=binding.user,
        organization=organization, provider=provider), "pk", None)
        for provider in selected_input_sources if provider not in {"gmail", "manual_documents"}}
    if "gmail" in selected_input_sources:
        pins["gmail"] = google_connection_id
    run_request["source_connection_pins"] = pins
    run_request["input_sources"] = list(selected_input_sources)
    run_request["force_regenerate"] = bool(force_regenerate)
    if MANUAL_DOCUMENTS_SOURCE in selected_source_set:
        run_request["manual_document_ids"] = _normalize_manual_document_id_list(manual_document_ids)
        run_request["manual_summary"] = str(manual_summary or "").strip()
    if ExternalServiceProvider.NOTION in selected_source_set:
        notion_connection = ExternalServiceConnection.objects.filter(user=binding.user, organization=organization,
            provider=ExternalServiceProvider.NOTION, pk=pins.get("notion") or 0).first()
        if notion_connection is not None:
            if notion_connection.organization_id != organization.id:
                notion_connection.organization = organization
                notion_connection.save(update_fields=["organization", "updated_at"])
            run_request["notion_connection_id"] = notion_connection.id
    selected_ga_property_ids = []
    if ExternalServiceProvider.GOOGLE_ANALYTICS in selected_source_set:
        ga_connection = ExternalServiceConnection.objects.filter(user=binding.user, organization=organization,
            provider=ExternalServiceProvider.GOOGLE_ANALYTICS, pk=pins.get("google_analytics") or 0).first()
        if ga_connection is not None:
            if ga_connection.organization_id != organization.id:
                ga_connection.organization = organization
                ga_connection.save(update_fields=["organization", "updated_at"])
            run_request["google_analytics_connection_id"] = ga_connection.id
            selected_ga_property_ids = [
                selection.property_id
                for selection in GoogleAnalyticsPropertySelection.objects.filter(
                    connection=ga_connection,
                    selected=True,
                ).order_by("property_display_name", "property_id")
            ]
            if automatic_source_scope:
                selected_ga_property_ids = run_request["automatic_source_scope"].get("google_analytics", [])
            run_request["google_analytics_property_ids"] = selected_ga_property_ids
    selected_slack_channels = []
    if ExternalServiceProvider.SLACK in selected_source_set:
        # Exact connector selection is populated below while the canonical
        # Slack authority lock is held.
        run_request["slack_channel_ids"] = selected_slack_channels
    selected_linear_projects = []
    if ExternalServiceProvider.LINEAR in selected_source_set:
        selected_linear_projects = [
            selection.linear_project_id
            for selection in LinearProjectSelection.objects.filter(
                organization=organization,
                selected=True,
                connection_id=pins.get("linear") or 0,
            ).exclude(connection__status=ExternalServiceConnectionStatus.DISCONNECTED)
        ]
        if automatic_source_scope:
            selected_linear_projects = run_request["automatic_source_scope"].get("linear", [])
        run_request["linear_project_ids"] = selected_linear_projects
    # Admission stores only intent. Source context and accounting reports are
    # prepared by the durable preflight stage after every selected read works.
    with transaction.atomic():
        run = ContentFactoryRun.objects.create(
            run_id=f"startup-update-{uuid.uuid4()}",
            workflow=STARTUP_UPDATE_WORKFLOW,
            domain=organization.domain,
            slack_user_id=str(binding.user_id),
            status=ContentFactoryRunStatus.QUEUED,
            current_step=step_order[0],
            approval_state=ContentFactoryApprovalState.NOT_REQUIRED,
            step_order=step_order,
            run_request=run_request,
            result={},
            acceptance_summary={},
            verification_summary={},
        )
        reconcile_startup_update_run_source_steps(
            run=run,
            input_sources=selected_input_sources,
        )
    if google_connection is not None and "gmail" in selected_source_set:
        GmailSyncCursor.objects.get_or_create(
            organization=organization,
            google_connection=google_connection,
            defaults={
                "backfill_window_start": backfill_start,
                "backfill_window_end": backfill_end,
            },
        )
    return run




def _iso_date(value) -> str | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _iso_datetime(value) -> str | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def build_cancel_backup_for_draft(draft: MonthlyUpdateDraft) -> dict:
    return {
        "draft_id": draft.pk,
        "creation_key": str(draft.creation_key) if draft.creation_key else None,
        "update_date": draft.update_date.isoformat() if draft.update_date else None,
        "first_published_at": _iso_datetime(draft.first_published_at),
        "current_revision_id": draft.current_revision_id,
        "published_revision_id": draft.published_revision_id,
        "run_id": getattr(draft.run, "run_id", None),
        "month": draft.month.isoformat(),
        "status": draft.status,
        "title": draft.title,
        "model_name": draft.model_name,
        "groundedness_status": draft.groundedness_status,
        "structured_memo": draft.structured_memo or {},
        "rendered_markdown": draft.rendered_markdown or "",
        "evidence_event_ids": list(draft.evidence_event_ids or []),
        "evidence_metric_ids": list(draft.evidence_metric_ids or []),
        "carry_forward_event_ids": list(draft.carry_forward_event_ids or []),
        "groundedness_notes": draft.groundedness_notes or "",
        "ready_at": _iso_datetime(draft.ready_at),
        "audience_visibility": list(draft.audience_visibility or []),
        "published_at": _iso_datetime(draft.published_at),
    }


def _source_output_run_id(record):
    if record.run_id is None:
        return None
    return ContentFactoryRun.objects.values_list("run_id", flat=True).get(pk=record.run_id)


def build_cancel_backup_for_event(event: StartupEvent) -> dict:
    return {
        "run_id": _source_output_run_id(event),
        "canonical_key": event.canonical_key,
        "event_type": event.event_type,
        "title": event.title,
        "summary": event.summary or "",
        "event_date": _iso_date(event.event_date),
        "month_bucket": event.month_bucket.isoformat(),
        "date_precision": event.date_precision,
        "sentiment": event.sentiment or "",
        "investor_importance": event.investor_importance,
        "quantitative_facts": list(event.quantitative_facts or []),
        "evidence_message_ids": list(event.evidence_message_ids or []),
        "evidence_attachment_ids": list(event.evidence_attachment_ids or []),
        "source_thread_ids": list(event.source_thread_ids or []),
        "confidence": event.confidence,
        "status": event.status,
        "needs_review": bool(event.needs_review),
        "merge_notes": event.merge_notes or "",
    }


def build_cancel_backup_for_metric(metric: StartupMetricObservation) -> dict:
    return {
        "run_id": _source_output_run_id(metric),
        "source_thread_id": metric.source_thread_id,
        "metric_key": metric.metric_key,
        "metric_name": metric.metric_name,
        "value_text": metric.value_text,
        "value_number": str(metric.value_number) if metric.value_number is not None else None,
        "unit": metric.unit or "",
        "observed_at": _iso_datetime(metric.observed_at),
        "period_month": metric.period_month.isoformat(),
        "confidence": metric.confidence,
        "evidence_message_ids": list(metric.evidence_message_ids or []),
        "evidence_attachment_ids": list(metric.evidence_attachment_ids or []),
        "source_provider": metric.source_provider or "gmail",
        "source_record_ids": list(metric.source_record_ids or []),
        "source_metadata": metric.source_metadata or {},
        "summary": metric.summary or "",
    }


def _restore_cancelled_run_drafts(*, organization: Organization, backups: dict) -> int:
    restored = 0
    for snapshot in (backups or {}).values():
        month_value = date.fromisoformat(str(snapshot["month"]))
        lookup = {"pk": snapshot["draft_id"]} if snapshot.get("draft_id") else {"month": month_value, "creation_key__isnull": True}
        current = MonthlyUpdateDraft.objects.filter(organization=organization, **lookup).first()
        if snapshot.get("creation_key") and current is None:
            continue  # Never resurrect a removed independent publication from a cancelled worker.
        if current and current.current_revision_id:
            validation = current.current_revision.validation or {}
            if not current.run_id or validation.get("run_id") != current.run.run_id:
                continue  # Never undo a founder edit or publication when a worker is cancelled.
        previous_run = ContentFactoryRun.objects.filter(run_id=snapshot.get("run_id") or "").first()
        # Preserve the original first-ready stamp across cancel/restore so the
        # restore doesn't re-stamp (and thereby extend) time-based perks.
        ready_at_raw = snapshot.get("ready_at")
        ready_at = datetime.fromisoformat(str(ready_at_raw)) if ready_at_raw else None
        memo = dict(snapshot.get("structured_memo") or {})
        title = snapshot.get("title", "")
        if current is not None:
            from startup_updates.update_identity import saved_month_sequence, monthly_update_title
            sequence = saved_month_sequence(current)
            if sequence is not None:
                # An old backup must not erase identity assigned after it was captured.
                memo["_month_sequence"] = sequence
                title = monthly_update_title(month_value, sequence)
        MonthlyUpdateDraft.objects.update_or_create(
            organization=organization,
            **lookup,
            defaults={
                "month": month_value,
                "update_date": date.fromisoformat(snapshot["update_date"]) if snapshot.get("update_date") else None,
                "first_published_at": parse_datetime(snapshot["first_published_at"]) if snapshot.get("first_published_at") else None,
                "current_revision_id": snapshot.get("current_revision_id"),
                "published_revision_id": snapshot.get("published_revision_id"),
                "run": previous_run,
                "status": snapshot.get("status", MonthlyUpdateDraftStatus.DRAFT),
                "title": title,
                "model_name": snapshot.get("model_name", ""),
                "groundedness_status": snapshot.get("groundedness_status", "pending"),
                "structured_memo": memo,
                "rendered_markdown": snapshot.get("rendered_markdown", ""),
                "evidence_event_ids": snapshot.get("evidence_event_ids") or [],
                "evidence_metric_ids": snapshot.get("evidence_metric_ids") or [],
                "carry_forward_event_ids": snapshot.get("carry_forward_event_ids") or [],
                "groundedness_notes": snapshot.get("groundedness_notes", ""),
                "ready_at": ready_at,
                "audience_visibility": snapshot.get("audience_visibility") or ["just_me"],
                "published_at": parse_datetime(snapshot.get("published_at")) if snapshot.get("published_at") else None,
            },
        )
        restored += 1
    return restored


def _restore_cancelled_run_events(*, organization: Organization, backups: dict, target_pk=None, cancelled_run=None) -> int:
    restored = 0
    for snapshot in (backups or {}).values():
        previous_run = ContentFactoryRun.objects.only("pk").filter(run_id=snapshot.get("run_id") or "").first()
        if cancelled_run is not None and not StartupEvent.objects.select_for_update().filter(
            organization=organization, canonical_key=snapshot["canonical_key"], run=cancelled_run
        ).exists():
            continue
        StartupEvent.objects.update_or_create(
            organization=organization,
            **({"pk": target_pk} if target_pk is not None else {"canonical_key": snapshot["canonical_key"]}),
            defaults={
                "canonical_key": snapshot["canonical_key"],
                "run": previous_run,
                "event_type": snapshot["event_type"],
                "title": snapshot["title"],
                "summary": snapshot.get("summary", ""),
                "event_date": snapshot.get("event_date"),
                "month_bucket": date.fromisoformat(str(snapshot["month_bucket"])),
                "date_precision": snapshot.get("date_precision", "day"),
                "sentiment": snapshot.get("sentiment", ""),
                "investor_importance": snapshot.get("investor_importance", 3),
                "quantitative_facts": snapshot.get("quantitative_facts") or [],
                "evidence_message_ids": snapshot.get("evidence_message_ids") or [],
                "evidence_attachment_ids": snapshot.get("evidence_attachment_ids") or [],
                "source_thread_ids": snapshot.get("source_thread_ids") or [],
                "confidence": snapshot.get("confidence", 0.0),
                "status": snapshot.get("status", "open"),
                "needs_review": bool(snapshot.get("needs_review", False)),
                "merge_notes": snapshot.get("merge_notes", ""),
            },
        )
        restored += 1
    return restored


def _company_matches_organization(company, organization: Organization) -> bool:
    if company is None or organization is None:
        return False
    if getattr(company, "organization_id", None) == organization.id:
        return True
    return normalize_domain(getattr(company, "domain", "") or "") == organization.domain


def _default_audience_visibility_for_monthly_update(
    *,
    organization: Organization,
    run: Optional[ContentFactoryRun],
) -> list[str]:
    if run is None:
        return default_audience_visibility()

    binding_id = (run.run_request or {}).get("binding_id")
    if not binding_id:
        return default_audience_visibility()

    binding = (
        UserStartupBinding.objects
        .select_related("user")
        .filter(id=binding_id, organization=organization)
        .first()
    )
    if binding is None:
        return default_audience_visibility()

    from founder_tools.models import VibeRaisingProfile

    profile = (
        VibeRaisingProfile.objects
        .select_related("active_company")
        .prefetch_related("companies")
        .filter(user=binding.user)
        .first()
    )
    if profile is None:
        return default_audience_visibility()

    active_company = profile.active_company
    if _company_matches_organization(active_company, organization):
        selected = (run.run_request or {}).get('audience_visibility')
        if selected is not None:
            return normalize_audience_visibility(selected)
        return normalize_audience_visibility(active_company.default_audience_visibility)

    for company in profile.companies.all():
        if _company_matches_organization(company, organization):
            selected = (run.run_request or {}).get('audience_visibility')
            if selected is not None:
                return normalize_audience_visibility(selected)
            return normalize_audience_visibility(company.default_audience_visibility)

    return default_audience_visibility()


def _restore_cancelled_run_metrics(*, organization: Organization, backups: dict, target_pk=None, cancelled_run=None) -> int:
    restored = 0
    for snapshot in (backups or {}).values():
        previous_run = ContentFactoryRun.objects.only("pk").filter(run_id=snapshot.get("run_id") or "").first()
        identity = {
            "source_thread_id": snapshot.get("source_thread_id"),
            "source_provider": snapshot.get("source_provider") or "gmail",
            "metric_key": snapshot["metric_key"],
            "period_month": date.fromisoformat(str(snapshot["period_month"])),
            "value_text": snapshot["value_text"],
        }
        if cancelled_run is not None and not StartupMetricObservation.objects.select_for_update().filter(
            organization=organization, run=cancelled_run, **identity
        ).exists():
            continue
        StartupMetricObservation.objects.update_or_create(
            organization=organization,
            **({"pk": target_pk} if target_pk is not None else identity),
            defaults={
                **identity,
                "run": previous_run,
                "metric_name": snapshot["metric_name"],
                "value_number": Decimal(snapshot["value_number"]) if snapshot.get("value_number") not in (None, "") else None,
                "unit": snapshot.get("unit", ""),
                "observed_at": snapshot.get("observed_at"),
                "confidence": snapshot.get("confidence", 0.0),
                "evidence_message_ids": snapshot.get("evidence_message_ids") or [],
                "evidence_attachment_ids": snapshot.get("evidence_attachment_ids") or [],
                "source_record_ids": snapshot.get("source_record_ids") or [],
                "source_metadata": snapshot.get("source_metadata") or {},
                "summary": snapshot.get("summary", ""),
            },
        )
        restored += 1
    return restored


def _slack_public_ids_reference_connection(
    values: Any,
    *,
    connection_id: int,
    legacy_ids: set[str],
    allow_legacy: bool = False,
) -> bool:
    if not isinstance(values, (list, tuple, set)):
        return False
    for value in values:
        public_id = str(value or "")
        parsed = parse_slack_thread_public_id(public_id)
        if parsed is not None and parsed[0] == connection_id:
            return True
        if allow_legacy and public_id in legacy_ids:
            return True
    return False


def _run_uses_slack_connection(
    run: Optional[ContentFactoryRun],
    connection_id: int,
) -> bool:
    if run is None:
        return False
    authority = slack_run_authority_from_request(run.run_request)
    return authority is not None and authority.connection_id == connection_id


def _run_can_own_legacy_slack_lineage(
    run: Optional[ContentFactoryRun],
    *,
    connection: ExternalServiceConnection,
) -> bool:
    if run is None:
        return False
    authority = slack_run_authority_from_request(run.run_request)
    if authority is not None:
        return authority.connection_id == connection.pk
    if slack_run_authority_is_present(run.run_request):
        return False
    input_sources = (run.run_request or {}).get("input_sources") or []
    if ExternalServiceProvider.SLACK not in input_sources:
        return False
    binding_id = (run.run_request or {}).get("binding_id")
    return UserStartupBinding.objects.filter(
        pk=binding_id,
        organization_id=connection.organization_id,
        user_id=connection.user_id,
    ).exists()


def _event_has_slack_connection_lineage(
    event: StartupEvent,
    *,
    connection: ExternalServiceConnection,
    legacy_thread_ids: set[str],
    source_message_ids: set[str],
) -> bool:
    if _slack_public_ids_reference_connection(
        event.source_thread_ids,
        connection_id=connection.pk,
        legacy_ids=legacy_thread_ids,
    ):
        return True
    allow_unscoped = _run_can_own_legacy_slack_lineage(
        event.run,
        connection=connection,
    )
    return allow_unscoped and (
        _slack_public_ids_reference_connection(
            event.source_thread_ids,
            connection_id=connection.pk,
            legacy_ids=legacy_thread_ids,
            allow_legacy=True,
        )
        or bool(source_message_ids.intersection(event.evidence_message_ids or []))
    )


def _metric_has_slack_connection_lineage(
    metric: StartupMetricObservation,
    *,
    connection: ExternalServiceConnection,
    legacy_thread_ids: set[str],
    source_message_ids: set[str],
) -> bool:
    metadata = metric.source_metadata or {}
    try:
        if int(metadata.get("slack_connection_id")) == connection.pk:
            return True
    except (TypeError, ValueError):
        pass
    if _slack_public_ids_reference_connection(
        [metadata.get("slack_thread_id")],
        connection_id=connection.pk,
        legacy_ids=legacy_thread_ids,
    ):
        return True
    allow_unscoped = _run_can_own_legacy_slack_lineage(
        metric.run,
        connection=connection,
    )
    return allow_unscoped and (
        _slack_public_ids_reference_connection(
            [metadata.get("slack_thread_id")],
            connection_id=connection.pk,
            legacy_ids=legacy_thread_ids,
            allow_legacy=True,
        )
        or bool(source_message_ids.intersection(metric.source_record_ids or []))
        or bool(source_message_ids.intersection(metric.evidence_message_ids or []))
    )


def _backup_previous_run(snapshot: dict) -> Optional[ContentFactoryRun]:
    previous_run_id = str(snapshot.get("run_id") or "")
    if not previous_run_id:
        return None
    return ContentFactoryRun.objects.only("run_request").filter(run_id=previous_run_id).first()


def _normalized_identifier_set(values: Any) -> set[str]:
    if not isinstance(values, (list, tuple, set)):
        return set()
    return {str(value) for value in values if value not in (None, "")}


def _event_backup_is_safe_to_restore(
    snapshot: dict,
    *,
    connection: ExternalServiceConnection,
    legacy_thread_ids: set[str],
    source_message_ids: set[str],
) -> bool:
    previous_run = _backup_previous_run(snapshot)
    if snapshot.get("run_id") and previous_run is None:
        # A deleted prior run removes the only reliable legacy authority link.
        # Never restore opaque content whose provenance can no longer be proved.
        return False
    if previous_run is not None and _run_can_own_legacy_slack_lineage(
        previous_run,
        connection=connection,
    ):
        return False
    if _slack_public_ids_reference_connection(
        snapshot.get("source_thread_ids"),
        connection_id=connection.pk,
        legacy_ids=legacy_thread_ids,
        allow_legacy=previous_run is None,
    ):
        return False
    if previous_run is None and source_message_ids.intersection(
        snapshot.get("evidence_message_ids") or []
    ):
        return False
    return True


def _metric_backup_is_safe_to_restore(
    snapshot: dict,
    *,
    connection: ExternalServiceConnection,
    legacy_thread_ids: set[str],
    source_message_ids: set[str],
) -> bool:
    previous_run = _backup_previous_run(snapshot)
    if snapshot.get("run_id") and previous_run is None:
        return False
    if previous_run is None and (
        snapshot.get("source_provider") or "gmail"
    ) == ExternalServiceProvider.SLACK:
        return False
    if previous_run is not None and _run_can_own_legacy_slack_lineage(
        previous_run,
        connection=connection,
    ):
        return False
    metadata = snapshot.get("source_metadata") or {}
    try:
        if int(metadata.get("slack_connection_id")) == connection.pk:
            return False
    except (TypeError, ValueError):
        pass
    if _slack_public_ids_reference_connection(
        [metadata.get("slack_thread_id")],
        connection_id=connection.pk,
        legacy_ids=legacy_thread_ids,
        allow_legacy=previous_run is None,
    ):
        return False
    if previous_run is None and (
        source_message_ids.intersection(snapshot.get("source_record_ids") or [])
        or source_message_ids.intersection(snapshot.get("evidence_message_ids") or [])
    ):
        return False
    return True


def _draft_backup_is_safe_to_restore(
    snapshot: dict,
    *,
    connection: ExternalServiceConnection,
    event_ids: set[int],
    metric_ids: set[int],
) -> bool:
    previous_run = _backup_previous_run(snapshot)
    if snapshot.get("run_id") and previous_run is None:
        return False
    if previous_run is not None and _run_can_own_legacy_slack_lineage(
        previous_run,
        connection=connection,
    ):
        return False
    event_id_values = {str(item) for item in event_ids}
    metric_id_values = {str(item) for item in metric_ids}
    return not (
        event_id_values.intersection(
            _normalized_identifier_set(snapshot.get("evidence_event_ids"))
            | _normalized_identifier_set(snapshot.get("carry_forward_event_ids"))
        )
        or metric_id_values.intersection(
            _normalized_identifier_set(snapshot.get("evidence_metric_ids"))
        )
    )


def _clean_slack_lineage_backups(
    backups: dict,
    *,
    connection: ExternalServiceConnection,
    legacy_thread_ids: set[str],
    source_message_ids: set[str],
    event_ids: set[int],
    metric_ids: set[int],
) -> dict:
    return {
        "events": {
            key: snapshot
            for key, snapshot in (backups.get("events") or {}).items()
            if _event_backup_is_safe_to_restore(
                snapshot,
                connection=connection,
                legacy_thread_ids=legacy_thread_ids,
                source_message_ids=source_message_ids,
            )
        },
        "metrics": {
            key: snapshot
            for key, snapshot in (backups.get("metrics") or {}).items()
            if _metric_backup_is_safe_to_restore(
                snapshot,
                connection=connection,
                legacy_thread_ids=legacy_thread_ids,
                source_message_ids=source_message_ids,
            )
        },
        "drafts": {
            key: snapshot
            for key, snapshot in (backups.get("drafts") or {}).items()
            if _draft_backup_is_safe_to_restore(
                snapshot,
                connection=connection,
                event_ids=event_ids,
                metric_ids=metric_ids,
            )
        },
    }


def _payload_references_slack_lineage(
    value: Any,
    *,
    connection_id: int,
    legacy_thread_ids: set[str],
    source_message_ids: set[str],
    event_ids: set[int],
    metric_ids: set[int],
    field_name: str = "",
) -> bool:
    normalized_field = str(field_name or "").lower()
    event_id_values = {str(item) for item in event_ids}
    metric_id_values = {str(item) for item in metric_ids}
    if normalized_field in {
        "event_id",
        "evidence_event_ids",
        "carry_forward_event_ids",
    } and (
        {str(value)}.intersection(event_id_values)
        if not isinstance(value, (list, tuple, set))
        else _normalized_identifier_set(value).intersection(event_id_values)
    ):
        return True
    if normalized_field in {"metric_id", "evidence_metric_ids"} and (
        {str(value)}.intersection(metric_id_values)
        if not isinstance(value, (list, tuple, set))
        else _normalized_identifier_set(value).intersection(metric_id_values)
    ):
        return True
    if normalized_field == "slack_connection_id" and str(value) == str(connection_id):
        return True
    if isinstance(value, dict):
        return any(
            _payload_references_slack_lineage(
                nested,
                connection_id=connection_id,
                legacy_thread_ids=legacy_thread_ids,
                source_message_ids=source_message_ids,
                event_ids=event_ids,
                metric_ids=metric_ids,
                field_name=key,
            )
            for key, nested in value.items()
        )
    if isinstance(value, (list, tuple, set)):
        return any(
            _payload_references_slack_lineage(
                nested,
                connection_id=connection_id,
                legacy_thread_ids=legacy_thread_ids,
                source_message_ids=source_message_ids,
                event_ids=event_ids,
                metric_ids=metric_ids,
                field_name=field_name,
            )
            for nested in value
        )
    if isinstance(value, str):
        parsed = parse_slack_thread_public_id(value)
        return bool(
            (parsed is not None and parsed[0] == connection_id)
            or value in legacy_thread_ids
            or value in source_message_ids
        )
    return False


def clear_slack_connection_startup_lineage_locked(
    connection: ExternalServiceConnection,
) -> None:
    """Erase startup-update data derived from a revoked Slack authority.

    The caller holds the canonical user/grant/connection locks.  This function
    takes run and output locks only after them, matching worker lock order.  It
    intentionally targets every generation for the connection id: disconnect
    advances the user generation before clearing each row.
    """

    if connection.organization_id is None:
        return

    # The locked connection prevents any authorised Slack writer from changing
    # these rows. Read raw provenance first, then freeze every organization run
    # before output rows. Mixed-source workers use connection -> run -> output,
    # while non-Slack-only workers take only their run -> output; neither can
    # publish a stale snapshot after this point.
    thread_artifacts = list(
        SlackThreadArtifact.objects.filter(connection=connection).only(
            "channel_id", "thread_ts", "source_message_ids"
        )
    )
    legacy_thread_ids = {
        f"slack:{thread.channel_id}:{thread.thread_ts}"
        for thread in thread_artifacts
    }
    source_message_ids = {
        str(source_id)
        for thread in thread_artifacts
        for source_id in (thread.source_message_ids or [])
        if str(source_id or "")
    }

    organization = connection.organization
    runs = list(
        ContentFactoryRun.objects.select_for_update()
        .filter(organization=organization)
        .order_by("id")
    )
    runs_by_id = {run.pk: run for run in runs}
    authority_run_ids: set[int] = {
        run.pk
        for run in runs
        if run.workflow == STARTUP_UPDATE_WORKFLOW
        and (
            _run_uses_slack_connection(run, connection.pk)
            or _run_can_own_legacy_slack_lineage(run, connection=connection)
        )
    }

    candidate_events = list(
        StartupEvent.objects.select_related("run").filter(organization=organization)
    )
    event_ids: set[int] = set()
    for event in candidate_events:
        if _event_has_slack_connection_lineage(
            event,
            connection=connection,
            legacy_thread_ids=legacy_thread_ids,
            source_message_ids=source_message_ids,
        ):
            event_ids.add(event.pk)

    candidate_metrics = list(
        StartupMetricObservation.objects.select_related("run").filter(
            organization=organization,
        )
    )
    metric_ids: set[int] = set()
    for metric in candidate_metrics:
        if _metric_has_slack_connection_lineage(
            metric,
            connection=connection,
            legacy_thread_ids=legacy_thread_ids,
            source_message_ids=source_message_ids,
        ):
            metric_ids.add(metric.pk)

    cancel_run_ids = authority_run_ids | {
        event.run_id for event in candidate_events if event.pk in event_ids and event.run_id
    } | {
        metric.run_id
        for metric in candidate_metrics
        if metric.pk in metric_ids and metric.run_id
    }

    # A later non-Slack run may have overwritten the current canonical row but
    # retained the prior Slack value in its cancellation backup. Preserve the
    # current non-Slack row, while still treating its stable id as tainted for
    # transitive drafts/candidates and removing the hidden private snapshot.
    events_by_canonical_key = {
        event.canonical_key: event for event in candidate_events
    }
    metrics_by_identity = {
        (
            metric.source_thread_id,
            metric.source_provider or "gmail",
            metric.metric_key,
            metric.period_month.isoformat(),
            metric.value_text,
        ): metric
        for metric in candidate_metrics
    }
    from startup_updates import cancel_backup_rows
    for run in runs:
        cancel_backup_rows.scrub_slack(run, connection=connection, legacy_thread_ids=legacy_thread_ids,
            source_message_ids=source_message_ids, event_ids=event_ids, metric_ids=metric_ids)
        hidden_backups = get_startup_update_run_cancel_backups(run)
        for canonical_key, snapshot in (hidden_backups.get("events") or {}).items():
            if not _event_backup_is_safe_to_restore(
                snapshot,
                connection=connection,
                legacy_thread_ids=legacy_thread_ids,
                source_message_ids=source_message_ids,
            ):
                hidden_event = events_by_canonical_key.get(canonical_key)
                if hidden_event is not None:
                    event_ids.add(hidden_event.pk)
        for snapshot in (hidden_backups.get("metrics") or {}).values():
            if not _metric_backup_is_safe_to_restore(
                snapshot,
                connection=connection,
                legacy_thread_ids=legacy_thread_ids,
                source_message_ids=source_message_ids,
            ):
                hidden_metric = metrics_by_identity.get(
                    (
                        snapshot.get("source_thread_id"),
                        snapshot.get("source_provider") or "gmail",
                        snapshot.get("metric_key"),
                        str(snapshot.get("period_month") or ""),
                        snapshot.get("value_text"),
                    )
                )
                if hidden_metric is not None:
                    metric_ids.add(hidden_metric.pk)

    event_id_values = {str(item) for item in event_ids}
    metric_id_values = {str(item) for item in metric_ids}
    from startup_updates.models import MonthlyEvidenceSnapshot
    revoked_snapshot_ids = {
        pin["snapshot_id"] for run in runs if run.pk in cancel_run_ids
        for pin in (run.run_request or {}).get("evidence_snapshots", {}).values()
        if isinstance(pin, dict) and pin.get("snapshot_id")
    }
    from itertools import islice
    from startup_updates.models import MonthlyEvidenceFragment
    archived_ids = iter(event_id_values)
    while batch := list(islice(archived_ids, 512)):
        revoked_snapshot_ids.update(MonthlyEvidenceFragment.objects.filter(snapshot__organization=organization,
            section="events", offset=0, entry_key__in=batch).values_list("snapshot_id", flat=True))
    snapshots = MonthlyEvidenceSnapshot.objects.filter(organization=organization)
    from django.db import connections
    if connections[snapshots.db].vendor == "postgresql":
        from django.db.models import JSONField
        from django.db.models.expressions import RawSQL
        ids = snapshots.annotate(
            events=RawSQL("jsonb_path_query_array(payload, '$.events[*].id')", (), output_field=JSONField()),
            observations=RawSQL("jsonb_path_query_array(payload, '$.metrics[*].observation_id')", (), output_field=JSONField()),
        ).values_list("pk", "events", "observations").iterator(chunk_size=32)
    else:
        ids = ((pk, [item.get("id") for item in events or []], [item.get("observation_id") for item in metrics or []])
            for pk, events, metrics in snapshots.values_list("pk", "payload__events", "payload__metrics").iterator(chunk_size=16))
    for snapshot_id, events, observations in ids:
        if event_id_values.intersection(map(str, events)) or metric_id_values.intersection(map(str, observations)):
            revoked_snapshot_ids.add(snapshot_id)
    candidate_drafts = list(
        MonthlyUpdateDraft.objects.filter(organization=organization).only(
            "id",
            "run_id",
            "evidence_event_ids",
            "evidence_metric_ids",
            "carry_forward_event_ids",
        )
    )
    draft_ids = {
        draft.pk
        for draft in candidate_drafts
        if draft.run_id in cancel_run_ids
        or event_id_values.intersection(
            _normalized_identifier_set(draft.evidence_event_ids)
            | _normalized_identifier_set(draft.carry_forward_event_ids)
        )
        or metric_id_values.intersection(
            _normalized_identifier_set(draft.evidence_metric_ids)
        )
    }

    # Freeze every exact or transitively-derived row after all run locks are in
    # hand. Orphaned SET_NULL outputs are included and erased below.
    locked_drafts = list(
        MonthlyUpdateDraft.objects.select_for_update()
        .filter(pk__in=draft_ids)
        .order_by("id")
    )
    locked_events = list(
        StartupEvent.objects.select_for_update(of=("self",))
        .select_related("run")
        .filter(pk__in=event_ids)
        .order_by("id")
    )
    locked_metrics = list(
        StartupMetricObservation.objects.select_for_update(of=("self",))
        .select_related("run")
        .filter(pk__in=metric_ids)
        .order_by("id")
    )
    locked_events = [
        event
        for event in locked_events
        if _event_has_slack_connection_lineage(
            event,
            connection=connection,
            legacy_thread_ids=legacy_thread_ids,
            source_message_ids=source_message_ids,
        )
    ]
    locked_metrics = [
        metric
        for metric in locked_metrics
        if _metric_has_slack_connection_lineage(
            metric,
            connection=connection,
            legacy_thread_ids=legacy_thread_ids,
            source_message_ids=source_message_ids,
        )
    ]
    events_by_run: dict[Optional[int], list[StartupEvent]] = {}
    for event in locked_events:
        events_by_run.setdefault(event.run_id, []).append(event)
    metrics_by_run: dict[Optional[int], list[StartupMetricObservation]] = {}
    for metric in locked_metrics:
        metrics_by_run.setdefault(metric.run_id, []).append(metric)
    drafts_by_run: dict[Optional[int], list[MonthlyUpdateDraft]] = {}
    for draft in locked_drafts:
        drafts_by_run.setdefault(draft.run_id, []).append(draft)

    for run in runs:
        original_backups = get_startup_update_run_cancel_backups(run)
        backups = _clean_slack_lineage_backups(
            original_backups,
            connection=connection,
            legacy_thread_ids=legacy_thread_ids,
            source_message_ids=source_message_ids,
            event_ids=event_ids,
            metric_ids=metric_ids,
        )
        run_events = events_by_run.get(run.pk, [])
        for event in run_events:
            snapshot = (backups.get("events") or {}).get(event.canonical_key) or cancel_backup_rows.snapshot_for(run, cancel_backup_rows.EVENT, event.pk)
            if snapshot and _event_backup_is_safe_to_restore(
                snapshot,
                connection=connection,
                legacy_thread_ids=legacy_thread_ids,
                source_message_ids=source_message_ids,
            ):
                _restore_cancelled_run_events(
                    organization=organization,
                    backups={event.canonical_key: snapshot}, target_pk=event.pk,
                )
            else:
                event.delete()

        run_metrics = metrics_by_run.get(run.pk, [])
        for metric in run_metrics:
            backup_key = "|".join(
                [
                    str(metric.source_thread_id or ""),
                    metric.metric_key,
                    metric.period_month.isoformat(),
                    metric.value_text,
                ]
            )
            snapshot = cancel_backup_rows.snapshot_for(run, cancel_backup_rows.METRIC, metric.pk) or (backups.get("metrics") or {}).get(backup_key)
            if (
                snapshot
                and snapshot.get("source_thread_id") == metric.source_thread_id
                and (snapshot.get("source_provider") or "gmail")
                == metric.source_provider
                and _metric_backup_is_safe_to_restore(
                    snapshot,
                    connection=connection,
                    legacy_thread_ids=legacy_thread_ids,
                    source_message_ids=source_message_ids,
                )
            ):
                _restore_cancelled_run_metrics(
                    organization=organization,
                    backups={backup_key: snapshot}, target_pk=metric.pk,
                )
            else:
                metric.delete()

        for draft in drafts_by_run.get(run.pk, []):
            draft_key = draft.month.isoformat()
            snapshot = (backups.get("drafts") or {}).get(draft_key)
            if snapshot and _draft_backup_is_safe_to_restore(
                snapshot,
                connection=connection,
                event_ids=event_ids,
                metric_ids=metric_ids,
            ):
                _restore_cancelled_run_drafts(
                    organization=organization,
                    backups={draft_key: snapshot},
                )
            else:
                draft.delete()

        if run.pk in cancel_run_ids:
            request_payload = dict(run.run_request or {})
            historical_authority = slack_run_authority_from_request(request_payload)
            request_payload["slack_channel_ids"] = []
            external_context = dict(request_payload.get("external_context") or {})
            authority_payload = (
                historical_authority.as_dict()
                if historical_authority is not None
                else slack_run_authority_for_connection(connection).as_dict()
            )
            external_context["slack"] = {
                "source": "slack",
                "source_unavailable": True,
                "warnings": [
                    "Slack was disconnected and cached source data was erased."
                ],
                # Preserve the authority the worker actually observed. The
                # connection row has already advanced generation for DELETE.
                "authority": authority_payload,
            }
            request_payload["external_context"] = external_context

            result_payload = run.result if isinstance(run.result, dict) else {}
            operational_meta = result_payload.get(VALLEY_META_KEY)
            run.run_request = request_payload
            run.result = (
                {VALLEY_META_KEY: operational_meta}
                if isinstance(operational_meta, dict)
                else {}
            )
            run.acceptance_summary = {}
            run.verification_summary = {}
            run.status = ContentFactoryRunStatus.CANCELLED
            run.error = (
                "Slack source disconnected; cached Slack-derived outputs were erased."
            )
            run.resume_available = False
            run.save(
                update_fields=(
                    "run_request",
                    "result",
                    "acceptance_summary",
                    "verification_summary",
                    "status",
                    "error",
                    "resume_available",
                    "updated_at",
                )
            )
            run.source_extraction_receipts.all().delete()
            run.steps.filter(status=ContentFactoryStepStatus.RUNNING).update(
                status=ContentFactoryStepStatus.CANCELLED,
                message="Slack source disconnected.",
                completed_at=timezone.now(),
            )
            continue

        result_payload = dict(run.result or {}) if isinstance(run.result, dict) else {}
        inspect_payload = {
            key: value
            for key, value in result_payload.items()
            if key not in {VALLEY_META_KEY, RUN_CANCEL_BACKUPS_KEY}
        }
        lineage = dict(connection_id=connection.pk, legacy_thread_ids=legacy_thread_ids,
                       source_message_ids=source_message_ids, event_ids=event_ids, metric_ids=metric_ids)
        pins = (run.run_request or {}).get("evidence_snapshots") or {}
        used_revoked_snapshot = any(isinstance(pin, dict) and pin.get("snapshot_id") in revoked_snapshot_ids
                                    for pin in pins.values()) if isinstance(pins, dict) else False
        result_has_lineage = used_revoked_snapshot or _payload_references_slack_lineage(inspect_payload, **lineage)
        from startup_updates import receipt_rows
        if not result_has_lineage:
            scoped_receipts = run.source_extraction_receipts.exclude(provider__in=cancel_backup_rows.PROVIDERS)
            if not receipt_rows.enabled(run):
                scoped_receipts = scoped_receipts.filter(provider__in=("pulse_work_unit_v1", "pulse_curation_v1", "pulse_snapshot_queue_v1", "pulse_timeline_v1"))
            # Raw receipts used to be inside result and participated in the same
            # provenance check. Inspect them individually during source erasure.
            for provider, source_id, payload in scoped_receipts.values_list("provider", "source_id", "output").iterator(chunk_size=1):
                if provider == "pulse_timeline_v1" and isinstance(payload, dict):
                    key = str(payload.get("id"))
                    if ((source_id.endswith(":events") and key in event_id_values)
                        or (source_id.endswith(":metrics") and key in metric_id_values)):
                        result_has_lineage = True
                        break
                if _payload_references_slack_lineage(payload, **lineage):
                    result_has_lineage = True
                    break
        changed_fields = ["result", "updated_at"]
        if result_has_lineage:
            run.source_extraction_receipts.exclude(provider__in=cancel_backup_rows.PROVIDERS).delete()
            operational_meta = result_payload.get(VALLEY_META_KEY)
            run.result = (
                {VALLEY_META_KEY: operational_meta}
                if isinstance(operational_meta, dict)
                else {}
            )
            previous = (result_payload.get("_pulse_execution") or {}).get("token")
            if previous is not None and run.workflow == STARTUP_UPDATE_WORKFLOW and run.status in (
                    ContentFactoryRunStatus.RUNNING, ContentFactoryRunStatus.QUEUED):
                # The existing non-Slack run can keep working from clean
                # sources, but its old worker may still hold erased facts.
                run.result["_pulse_execution"] = {"token": int(previous) + 1}
                if used_revoked_snapshot:
                    run.status = ContentFactoryRunStatus.BLOCKED
                    run.resume_available = False
                    run.error = "An input was disconnected. Start a new update using the remaining sources."
                    changed_fields.extend(("status", "resume_available", "error"))
        if backups != original_backups or result_has_lineage:
            set_startup_update_run_cancel_backups(run, backups)
            run.save(update_fields=changed_fields)

    # SET_NULL outputs have no run whose backup can be safely restored. Their
    # exact source provenance is enough to erase them directly.
    for run_id, orphan_events in events_by_run.items():
        if run_id not in runs_by_id:
            for event in orphan_events:
                event.delete()
    for run_id, orphan_metrics in metrics_by_run.items():
        if run_id not in runs_by_id:
            for metric in orphan_metrics:
                metric.delete()
    for run_id, orphan_drafts in drafts_by_run.items():
        if run_id not in runs_by_id:
            for draft in orphan_drafts:
                draft.delete()

    # Historical revisions retain copied source text even if the current memo
    # no longer cites it. Erase that lineage across all revisions as well.
    MonthlyUpdateDraft.objects.filter(revisions__snapshot_id__in=revoked_snapshot_ids).delete()
    MonthlyEvidenceSnapshot.objects.filter(organization=organization, pk__in=revoked_snapshot_ids).delete()


def cancel_startup_update_run(
    *,
    run_id: str,
    organization: Organization,
    binding_id: int,
    google_connection_id: Optional[int],
    cancelled_by_user_id: int,
) -> dict:
    with transaction.atomic():
        run = ContentFactoryRun.objects.select_for_update().filter(
            run_id=run_id,
            workflow=STARTUP_UPDATE_WORKFLOW,
            domain=organization.domain,
        ).first()
        if run is None:
            raise ContentFactoryRun.DoesNotExist(run_id)

        run_binding_id = (run.run_request or {}).get("binding_id")
        if run_binding_id and int(run_binding_id) != int(binding_id):
            raise PermissionError("Run does not belong to the active binding.")

        run_google_connection_id = get_startup_update_run_google_connection_id(run)
        if (
            google_connection_id is not None
            and run_google_connection_id is not None
            and int(run_google_connection_id) != int(google_connection_id)
        ):
            raise PermissionError("Run does not belong to the active Gmail connection.")

        if run.status == ContentFactoryRunStatus.COMPLETED:
            return {
                "run": run,
                "cancel_applied": False,
                "cleanup": {"drafts_deleted": 0, "events_deleted": 0, "metrics_deleted": 0},
            }

        if run.status == ContentFactoryRunStatus.CANCELLED:
            return {
                "run": run,
                "cancel_applied": False,
                "cleanup": {"drafts_deleted": 0, "events_deleted": 0, "metrics_deleted": 0},
            }

        if run.status not in STARTUP_UPDATE_CANCELLABLE_STATUSES:
            return {
                "run": run,
                "cancel_applied": False,
                "cleanup": {"drafts_deleted": 0, "events_deleted": 0, "metrics_deleted": 0},
            }

        from startup_updates import cancel_backup_rows
        cancel_backup_rows.lock_writers(organization)
        backups = get_startup_update_run_cancel_backups(run)
        cancel_backup_rows.restore(run, organization, backups)
        _restore_cancelled_run_drafts(organization=organization, backups=backups.get("drafts") or {})
        _restore_cancelled_run_events(organization=organization, backups=backups.get("events") or {}, cancelled_run=run)
        _restore_cancelled_run_metrics(organization=organization, backups=backups.get("metrics") or {}, cancelled_run=run)

        drafts_deleted, _ = MonthlyUpdateDraft.objects.filter(run=run).delete()
        events_deleted, _ = StartupEvent.objects.filter(run=run).delete()
        metrics_deleted, _ = StartupMetricObservation.objects.filter(run=run).delete()

        meta = _get_run_meta(run)
        meta["retry_count"] = 0
        meta["last_error"] = ""
        meta["lease_owner"] = None
        meta["lease_expires_at"] = None
        meta["last_heartbeat_at"] = None
        meta["dead_letters"] = []
        cancelled_at = timezone.now()
        meta["cancellation"] = {
            "cancelled_at": cancelled_at.isoformat(),
            "cancelled_by_user_id": int(cancelled_by_user_id),
            "cancel_reason": "user_requested",
        }
        _set_run_meta(run, meta)
        run.result.update(cancellation_reason="owner_cancelled", cancelled_by="owner")

        run.status = ContentFactoryRunStatus.CANCELLED
        run.error = "Cancelled by user."
        run.resume_available = False
        run.save(update_fields=["status", "result", "error", "resume_available", "updated_at"])

        run.steps.filter(status=ContentFactoryStepStatus.RUNNING).update(
            status=ContentFactoryStepStatus.CANCELLED,
            message="Cancelled by user.",
            completed_at=cancelled_at,
            error="Cancelled by user.",
        )
        ContentFactoryRunStepAttempt.objects.filter(
            step__run=run,
            status=ContentFactoryStepStatus.RUNNING,
        ).update(
            status=ContentFactoryStepStatus.CANCELLED,
            message="Cancelled by user.",
            completed_at=cancelled_at,
            error="Cancelled by user.",
        )

        return {
            "run": run,
            "cancel_applied": True,
            "cleanup": {
                "drafts_deleted": int(drafts_deleted),
                "events_deleted": int(events_deleted),
                "metrics_deleted": int(metrics_deleted),
            },
        }


def maybe_start_startup_update_for_google_connection(
    *,
    user,
    google_connection,
    window_months: int = DEFAULT_BACKFILL_MONTHS,
) -> Optional[ContentFactoryRun]:
    if google_connection is None:
        return None

    binding = get_default_gmail_binding(user=user)
    if binding is None:
        return None

    if binding.google_connection_id != google_connection.id:
        binding.google_connection = google_connection
        binding.save(update_fields=["google_connection", "updated_at"])

    organization = binding.organization
    resolve_or_create_profile(domain=organization.domain)
    existing_run = get_open_startup_update_run(
        organization=organization,
        google_connection_id=google_connection.id,
    )
    run = create_startup_update_run(
        organization=organization,
        binding=binding,
        window_months=window_months,
    )
    reused_existing_run = existing_run is not None
    logger.info(
        "google_oauth_startup_update_run_%s",
        "reused" if reused_existing_run else "created",
        extra={
            "user_id": user.pk,
            "organization_id": organization.id,
            "run_id": run.run_id,
            "reused": reused_existing_run,
        },
    )
    if existing_run is None:
        def _dispatch_to_valley() -> None:
            record_valley_dispatch_result(run, notify_valley_run_created(run.run_id))

        transaction.on_commit(_dispatch_to_valley)
    return run


def score_message_for_profile(profile: StartupProfile, artifact: GmailMessageArtifact) -> tuple[int, list[str], str]:
    profile_signals = _profile_signal_lists(profile)
    own_domains = [domain for domain in profile_signals["domain_aliases"] if domain]
    haystack = _message_haystack(artifact, own_domains=own_domains)
    counterparty_domains = _counterparty_domains(artifact, own_domains=own_domains)
    internal_sender = _is_internal_sender(artifact, own_domains=own_domains)
    allowlist_reasons = _allowlist_override_reasons(
        haystack=haystack,
        counterparty_domains=counterparty_domains,
        internal_sender=internal_sender,
        profile_signals=profile_signals,
    )
    hard_irrelevant_reasons = _hard_irrelevant_reasons(artifact, haystack=haystack)

    if hard_irrelevant_reasons and not allowlist_reasons:
        return 0, hard_irrelevant_reasons, GmailRelevanceLabel.IRRELEVANT

    score = 50
    reasons = []

    if hard_irrelevant_reasons and allowlist_reasons:
        reasons.append("allowlist_override_hard_filter")

    if any(pattern in haystack for pattern in LOW_SIGNAL_PATTERNS):
        score -= 40
        reasons.append("matched_low_signal_pattern")

    if _match_any(profile_signals["company_aliases"] + profile_signals["positive_keywords"], haystack):
        score += 15
        reasons.append("matched_company_alias_or_positive_keyword")

    if _match_any(profile_signals["founder_names"] + profile_signals["team_names"], haystack):
        score += 15
        reasons.append("matched_founder_or_team_name")

    if _match_any(profile_signals["investor_names"], haystack):
        score += 20
        reasons.append("matched_investor_name")

    if _match_any(profile_signals["customer_names"] + profile_signals["prospect_names"], haystack):
        score += 15
        reasons.append("matched_customer_or_prospect_name")

    if _match_any(profile_signals["competitor_names"], haystack):
        score += 10
        reasons.append("matched_competitor_name")

    if _match_any(HIGH_SIGNAL_TERMS, haystack):
        score += 15
        reasons.append("matched_high_signal_term")

    if internal_sender:
        score += 25
        reasons.append("matched_company_domain")

    if any(domain and domain in counterparty_domains for domain in profile_signals["investor_domains"]):
        score += 20
        reasons.append("matched_investor_domain")

    if any(
        domain and domain in counterparty_domains
        for domain in profile_signals["customer_domains"] + profile_signals["prospect_domains"]
    ):
        score += 15
        reasons.append("matched_customer_or_prospect_domain")

    if any(domain and domain in counterparty_domains for domain in profile_signals["competitor_domains"]):
        score += 10
        reasons.append("matched_competitor_domain")

    if _match_any(profile_signals["negative_keywords"], haystack):
        score -= 20
        reasons.append("matched_negative_keyword")

    score = max(0, min(100, score))

    if score >= 80:
        label = GmailRelevanceLabel.RELEVANT
    elif score <= 20:
        label = GmailRelevanceLabel.IRRELEVANT
    else:
        label = GmailRelevanceLabel.AMBIGUOUS

    return score, _uniq(reasons), label


def apply_profile_scoring(
    profile: StartupProfile,
    artifact: GmailMessageArtifact,
    *,
    persist: bool = True,
) -> tuple[int, list[str], str]:
    score, reasons, label = score_message_for_profile(profile, artifact)
    artifact.heuristic_score = score
    artifact.heuristic_reasons = reasons
    if artifact.classified_at is None:
        artifact.relevance_label = label
    if artifact.classified_at is None:
        artifact.needs_thread_context = artifact.relevance_label in {
            GmailRelevanceLabel.RELEVANT, GmailRelevanceLabel.UPDATE_WORTHY, GmailRelevanceLabel.AMBIGUOUS,
        }
    elif artifact.relevance_label == GmailRelevanceLabel.UPDATE_WORTHY:
        # Old hydration workers could overwrite the classifier's decision.
        artifact.needs_thread_context = True

    if persist:
        update_fields = [
            "heuristic_score",
            "heuristic_reasons",
            "needs_thread_context",
            "updated_at",
        ]
        if artifact.classified_at is None:
            update_fields.insert(2, "relevance_label")
        artifact.save(update_fields=update_fields)

    return artifact.heuristic_score, artifact.heuristic_reasons, artifact.relevance_label


def _slack_thread_haystack(thread: SlackThreadArtifact) -> str:
    participant_summary = thread.participant_summary or {}
    participants = participant_summary.get("participants") if isinstance(participant_summary, dict) else []
    payload_text = " ".join(
        str(item.get("cleaned_text") or item.get("text") or "")
        for item in (thread.message_payloads or [])
        if isinstance(item, dict)
    )
    return " ".join(
        [
            thread.channel_name or "",
            thread.channel_id or "",
            thread.cleaned_text or "",
            payload_text,
            " ".join(str(item or "") for item in (participants or [])),
        ]
    ).lower()


def _slack_message_payload_text(payload: dict[str, Any]) -> str:
    return str(payload.get("cleaned_text") or payload.get("text") or "").strip()


def _is_short_slack_acknowledgement(text: str) -> bool:
    normalized = re.sub(r"[\W_]+", " ", str(text or "").lower()).strip()
    if not normalized:
        return True
    if normalized in {item.replace("+", "").strip() for item in SLACK_LOW_SIGNAL_PATTERNS}:
        return True
    words = normalized.split()
    return len(words) <= 3 and normalized in {"ok", "okay", "yes", "yep", "done", "nice", "cool", "thanks", "thank you"}


def score_slack_thread_for_profile(profile: StartupProfile, thread: SlackThreadArtifact) -> tuple[int, list[str], str, bool]:
    haystack = _slack_thread_haystack(thread)
    profile_signals = _profile_signal_lists(profile)
    allowlist_terms = (
        profile_signals["company_aliases"]
        + profile_signals["positive_keywords"]
        + profile_signals["founder_names"]
        + profile_signals["team_names"]
        + profile_signals["investor_names"]
        + profile_signals["customer_names"]
        + profile_signals["prospect_names"]
        + profile_signals["competitor_names"]
        + HIGH_SIGNAL_TERMS
    )
    allowlist_reasons = []
    if _match_any(allowlist_terms, haystack):
        allowlist_reasons.append("allowlist_profile_or_high_signal_term")

    payloads = [item for item in (thread.message_payloads or []) if isinstance(item, dict)]
    texts = [_slack_message_payload_text(item) for item in payloads]
    non_empty_texts = [text for text in texts if text]
    hard_reasons = []
    if not str(thread.cleaned_text or "").strip() and not non_empty_texts:
        hard_reasons.append("hard_filtered_empty_thread")
    if non_empty_texts and all(_is_short_slack_acknowledgement(text) for text in non_empty_texts):
        hard_reasons.append("hard_filtered_acknowledgement_only")
    if any(pattern in haystack for pattern in SLACK_HARD_IRRELEVANT_PATTERNS):
        hard_reasons.append("hard_filtered_slack_system_or_routine_automation")

    author_names = [
        str(item.get("author_name") or item.get("author_id") or "").lower()
        for item in payloads
    ]
    automation_authors = [
        name for name in author_names
        if any(pattern in name for pattern in SLACK_AUTOMATION_AUTHOR_PATTERNS)
    ]
    if automation_authors and len(automation_authors) >= max(len(author_names), 1):
        hard_reasons.append("hard_filtered_automation_author")

    if hard_reasons and not allowlist_reasons:
        return 0, _uniq(hard_reasons), GmailRelevanceLabel.IRRELEVANT, True

    score = 45
    reasons = []
    if hard_reasons and allowlist_reasons:
        reasons.append("allowlist_override_hard_filter")
    if any(pattern in haystack for pattern in SLACK_LOW_SIGNAL_PATTERNS):
        score -= 15
        reasons.append("matched_low_signal_slack_pattern")
    if _match_any(profile_signals["company_aliases"] + profile_signals["positive_keywords"], haystack):
        score += 15
        reasons.append("matched_company_alias_or_positive_keyword")
    if _match_any(profile_signals["founder_names"] + profile_signals["team_names"], haystack):
        score += 10
        reasons.append("matched_founder_or_team_name")
    if _match_any(profile_signals["investor_names"], haystack):
        score += 20
        reasons.append("matched_investor_name")
    if _match_any(profile_signals["customer_names"] + profile_signals["prospect_names"], haystack):
        score += 20
        reasons.append("matched_customer_or_prospect_name")
    if _match_any(profile_signals["competitor_names"], haystack):
        score += 10
        reasons.append("matched_competitor_name")
    if _match_any(HIGH_SIGNAL_TERMS, haystack):
        score += 20
        reasons.append("matched_high_signal_term")
    if _match_any(profile_signals["negative_keywords"], haystack):
        score -= 20
        reasons.append("matched_negative_keyword")

    score = max(0, min(100, score))
    if score >= 80:
        label = GmailRelevanceLabel.RELEVANT
    elif score <= 20:
        label = GmailRelevanceLabel.IRRELEVANT
    else:
        label = GmailRelevanceLabel.AMBIGUOUS
    return score, _uniq([*reasons, *allowlist_reasons]), label, False


def apply_slack_profile_scoring(
    profile: StartupProfile,
    thread: SlackThreadArtifact,
    *,
    persist: bool = True,
) -> tuple[int, list[str], str, bool]:
    score, reasons, label, hard_filtered = score_slack_thread_for_profile(profile, thread)
    thread.heuristic_score = score
    thread.heuristic_reasons = reasons
    if hard_filtered and thread.classified_at is None:
        thread.relevance_label = GmailRelevanceLabel.IRRELEVANT
        thread.relevance_score = 0.0
        thread.relevance_reason = ", ".join(reasons)
        thread.needs_extraction = False
        thread.classified_at = timezone.now()
    if persist:
        update_fields = [
            "heuristic_score",
            "heuristic_reasons",
            "updated_at",
        ]
        if hard_filtered:
            update_fields.extend([
                "relevance_label",
                "relevance_score",
                "relevance_reason",
                "needs_extraction",
                "classified_at",
            ])
        thread.save(update_fields=[*dict.fromkeys(update_fields)])
    return thread.heuristic_score, thread.heuristic_reasons, thread.relevance_label, hard_filtered


def _compact_text(value: str, *, max_chars: int) -> tuple[str, bool]:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    quote_markers = [
        "\nOn ",
        "\nFrom:",
        "\nSent:",
        "\n-----Original Message-----",
    ]
    cut_at = len(text)
    for marker in quote_markers:
        index = text.find(marker)
        if index > 0:
            cut_at = min(cut_at, index)
    lines = []
    for line in text[:cut_at].splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(">"):
            continue
        if stripped.lower() in {"unsubscribe", "view in browser"}:
            continue
        lines.append(stripped)
    compacted = "\n".join(lines).strip()
    truncated = False
    if len(compacted) > max_chars:
        compacted = compacted[:max_chars].rstrip()
        truncated = True
    return compacted, truncated or cut_at < len(text)


def _payload_is_high_signal(payload: dict[str, Any], profile: StartupProfile) -> bool:
    haystack = " ".join(
        [
            str(payload.get("subject") or ""),
            str(payload.get("from_address") or ""),
            str(payload.get("author_name") or ""),
            _slack_message_payload_text(payload),
        ]
    ).lower()
    profile_signals = _profile_signal_lists(profile)
    terms = (
        profile_signals["company_aliases"]
        + profile_signals["positive_keywords"]
        + profile_signals["founder_names"]
        + profile_signals["team_names"]
        + profile_signals["investor_names"]
        + profile_signals["customer_names"]
        + profile_signals["prospect_names"]
        + HIGH_SIGNAL_TERMS
    )
    return _match_any(terms, haystack)


def compact_gmail_thread_bundle(
    thread: GmailThreadArtifact,
    *,
    profile: StartupProfile,
    attachments: list[Any],
) -> dict[str, Any]:
    payloads = [item for item in (thread.message_payloads or []) if isinstance(item, dict)]
    important_ids = {
        str(item.get("message_id") or "")
        for item in payloads
        if _payload_is_high_signal(item, profile)
    }
    if not important_ids and payloads:
        important_ids.add(str(payloads[-1].get("message_id") or ""))

    kept_payloads = []
    omitted_count = 0
    used_chars = 0
    for index, payload in enumerate(payloads):
        message_id = str(payload.get("message_id") or "")
        keep = (
            message_id in important_ids
            or index == 0
            or index >= len(payloads) - 3
            or len(kept_payloads) < 4
        )
        if not keep:
            omitted_count += 1
            continue
        compacted_text, truncated = _compact_text(
            str(payload.get("cleaned_text") or ""),
            max_chars=2500,
        )
        if used_chars + len(compacted_text) > GMAIL_COMPACT_MAX_CHARS and kept_payloads:
            omitted_count += 1
            continue
        compacted_payload = {**payload, "cleaned_text": compacted_text}
        if truncated:
            compacted_payload["compression_note"] = "quoted_or_long_text_trimmed"
        kept_payloads.append(compacted_payload)
        used_chars += len(compacted_text)
        if len(kept_payloads) >= GMAIL_COMPACT_MAX_MESSAGES:
            omitted_count += max(len(payloads) - index - 1, 0)
            break

    cleaned_text = "\n\n".join(
        str(item.get("cleaned_text") or "").strip()
        for item in kept_payloads
        if str(item.get("cleaned_text") or "").strip()
    )
    compression_notes = []
    if omitted_count:
        compression_notes.append(f"omitted_{omitted_count}_low_signal_or_over_budget_messages")
    return {
        "gmail_thread_id": thread.gmail_thread_id,
        "source_message_ids": thread.source_message_ids or [],
        "source_message_count": thread.source_message_count,
        "cleaned_text": cleaned_text or thread.cleaned_text[:GMAIL_COMPACT_MAX_CHARS],
        "participant_summary": {
            **(thread.participant_summary or {}),
            "compression": {
                "original_message_count": len(payloads),
                "kept_message_count": len(kept_payloads),
                "omitted_message_count": omitted_count,
            },
        },
        "message_payloads": kept_payloads,
        "attachments": attachments,
        "omitted_message_count": omitted_count,
        "compression_notes": compression_notes,
    }


def compact_slack_thread_bundle(
    thread: SlackThreadArtifact,
    *,
    slack_thread_id: str,
    activity_period=None,
) -> dict[str, Any]:
    from startup_updates.activity_scope import message_in_activity_window
    payloads = [item for item in (thread.message_payloads or []) if isinstance(item, dict)
        and message_in_activity_window(item, activity_period)]
    hint_ids = set()
    extraction_hints = thread.extraction_hints or {}
    if isinstance(extraction_hints, dict):
        hint_ids = {str(item or "") for item in extraction_hints.get("important_message_ids") or []}

    kept_payloads = []
    omitted_count = 0
    used_chars = 0
    for index, payload in enumerate(payloads):
        message_id = str(payload.get("message_id") or "")
        text = _slack_message_payload_text(payload)
        high_signal = any(term in text.lower() for term in HIGH_SIGNAL_TERMS)
        keep = (
            message_id in hint_ids
            or high_signal
            or index == 0
            or index >= len(payloads) - 5
            or len(kept_payloads) < 6
        )
        if not keep:
            omitted_count += 1
            continue
        compacted_text, truncated = _compact_text(text, max_chars=1000)
        if used_chars + len(compacted_text) > SLACK_COMPACT_MAX_CHARS and kept_payloads:
            omitted_count += 1
            continue
        compacted_payload = {**payload, "cleaned_text": compacted_text}
        if truncated:
            compacted_payload["compression_note"] = "long_text_trimmed"
        kept_payloads.append(compacted_payload)
        used_chars += len(compacted_text)
        if len(kept_payloads) >= SLACK_COMPACT_MAX_MESSAGES:
            omitted_count += max(len(payloads) - index - 1, 0)
            break

    lines = []
    for item in kept_payloads:
        posted = item.get("posted_at") or item.get("message_ts") or ""
        author = item.get("author_name") or item.get("author_id") or "Slack user"
        text = item.get("cleaned_text") or ""
        if text:
            lines.append(f"[{posted}] {author}: {text}")

    compression_notes = []
    if omitted_count:
        compression_notes.append(f"omitted_{omitted_count}_low_signal_or_over_budget_messages")
    return {
        "slack_thread_id": slack_thread_id,
        "channel_id": thread.channel_id,
        "channel_name": thread.channel_name,
        "thread_ts": thread.thread_ts,
        "source_message_ids": [item.get("message_id") for item in payloads] if activity_period else thread.source_message_ids or [],
        "source_message_count": len(payloads) if activity_period else thread.source_message_count,
        "cleaned_text": "\n".join(lines) or ("" if activity_period else thread.cleaned_text[:SLACK_COMPACT_MAX_CHARS]),
        "participant_summary": {
            **(thread.participant_summary or {}),
            "compression": {
                "original_message_count": len(payloads),
                "kept_message_count": len(kept_payloads),
                "omitted_message_count": omitted_count,
            },
        },
        "message_payloads": kept_payloads,
        "heuristic_score": thread.heuristic_score,
        "heuristic_reasons": thread.heuristic_reasons or [],
        "relevance_score": thread.relevance_score,
        "relevance_reason": thread.relevance_reason,
        "extraction_hints": extraction_hints if isinstance(extraction_hints, dict) else {},
        "omitted_message_count": omitted_count,
        "compression_notes": compression_notes,
    }


def _linear_project_public_id(project: LinearProjectArtifact) -> str:
    return f"linear:project:{project.linear_project_id}"


def _linear_issue_public_id(issue: LinearIssueArtifact) -> str:
    return f"linear:issue:{issue.identifier or issue.linear_issue_id}"


def _linear_update_public_id(update: LinearProjectUpdateArtifact) -> str:
    return f"linear:update:{update.linear_project_update_id}"


def compact_linear_project_bundle(project: LinearProjectArtifact, *, activity_period=None) -> dict[str, Any]:
    extraction_hints = project.extraction_hints if isinstance(project.extraction_hints, dict) else {}
    important_issue_ids = {str(item or "") for item in extraction_hints.get("important_issue_ids") or []}
    important_update_ids = {str(item or "") for item in extraction_hints.get("important_update_ids") or []}

    issue_queryset = project.issues.order_by("-updated_at_linear", "-id")
    update_queryset = project.project_updates.order_by("-updated_at_linear", "-id")
    from startup_updates.activity_scope import activity_window
    window = activity_window(activity_period)
    if window:
        issue_queryset = issue_queryset.filter(updated_at_linear__gte=window[0], updated_at_linear__lt=window[1])
        update_queryset = update_queryset.filter(updated_at_linear__gte=window[0], updated_at_linear__lt=window[1])
    issues = []
    omitted_issue_count = 0
    for index, issue in enumerate(issue_queryset):
        public_id = _linear_issue_public_id(issue)
        high_signal = any(term in " ".join([issue.title or "", issue.description or ""]).lower() for term in HIGH_SIGNAL_TERMS)
        keep = (
            public_id in important_issue_ids
            or issue.identifier in important_issue_ids
            or high_signal
            or index < LINEAR_COMPACT_MAX_ISSUES
        )
        if not keep:
            omitted_issue_count += 1
            continue
        description, truncated = _compact_text(issue.description or "", max_chars=1000)
        issues.append(
            {
                "issue_id": public_id,
                "identifier": issue.identifier,
                "title": issue.title,
                "description": description,
                "state_name": issue.state_name,
                "state_type": issue.state_type,
                "priority": issue.priority,
                "priority_label": issue.priority_label,
                "assignee_name": issue.assignee_name,
                "labels": issue.label_names or [],
                "due_date": issue.due_date.isoformat() if issue.due_date else None,
                "updated_at": issue.updated_at_linear.isoformat() if issue.updated_at_linear else None,
                "url": issue.url,
                "compression_note": "long_description_trimmed" if truncated else "",
            }
        )
        if len(issues) >= LINEAR_COMPACT_MAX_ISSUES:
            omitted_issue_count += max(issue_queryset.count() - index - 1, 0)
            break

    updates = []
    omitted_update_count = 0
    used_chars = 0
    for index, update in enumerate(update_queryset):
        public_id = _linear_update_public_id(update)
        body, truncated = _compact_text(update.body or "", max_chars=1800)
        keep = public_id in important_update_ids or index < LINEAR_COMPACT_MAX_UPDATES
        if not keep:
            omitted_update_count += 1
            continue
        if used_chars + len(body) > LINEAR_COMPACT_MAX_CHARS and updates:
            omitted_update_count += 1
            continue
        updates.append(
            {
                "update_id": public_id,
                "body": body,
                "health": update.health,
                "author_name": update.author_name,
                "updated_at": update.updated_at_linear.isoformat() if update.updated_at_linear else None,
                "url": update.url,
                "compression_note": "long_body_trimmed" if truncated else "",
            }
        )
        used_chars += len(body)

    project_updated = parse_datetime(str((project.raw_payload or {}).get("updatedAt") or ""))
    project_in_period = not window or bool(project_updated and timezone.is_aware(project_updated) and window[0] <= project_updated < window[1])
    source_record_ids = [_linear_project_public_id(project)] if project_in_period else []
    source_record_ids.extend(item["update_id"] for item in updates)
    source_record_ids.extend(item["issue_id"] for item in issues)
    compression_notes = []
    if omitted_issue_count:
        compression_notes.append(f"omitted_{omitted_issue_count}_low_signal_or_over_budget_issues")
    if omitted_update_count:
        compression_notes.append(f"omitted_{omitted_update_count}_over_budget_updates")

    return {
        "linear_project_id": _linear_project_public_id(project),
        "has_period_activity": not window or bool(issues or updates) or any(
            window[0] <= stamp < window[1]
            for key in ("createdAt", "updatedAt", "startedAt", "completedAt", "canceledAt")
            if (stamp := parse_datetime(str((project.raw_payload or {}).get(key) or ""))) and timezone.is_aware(stamp)
        ),
        "project_id": project.linear_project_id,
        "project_name": project.name,
        "description": (project.description[:1500]) if project_in_period else None,
        "status_name": (project.status_name) if project_in_period else None,
        "status_type": (project.status_type) if project_in_period else None,
        "health": (project.health) if project_in_period else None,
        "progress": (project.progress) if project_in_period else None,
        "scope": (project.scope) if project_in_period else None,
        "priority": (project.priority) if project_in_period else None,
        "lead_name": (project.lead_name) if project_in_period else None,
        "team_names": (project.team_names or []) if project_in_period else None,
        "start_date": (project.start_date.isoformat() if project.start_date else None) if project_in_period else None,
        "target_date": (project.target_date.isoformat() if project.target_date else None) if project_in_period else None,
        "url": project.url,
        "source_record_ids": source_record_ids,
        "issues": issues,
        "updates": updates,
        "issue_count": issue_queryset.count(),
        "update_count": update_queryset.count(),
        "heuristic_score": project.heuristic_score,
        "heuristic_reasons": project.heuristic_reasons or [],
        "relevance_score": project.relevance_score,
        "relevance_reason": project.relevance_reason,
        "extraction_hints": extraction_hints,
        "omitted_issue_count": omitted_issue_count,
        "omitted_update_count": omitted_update_count,
        "compression_notes": compression_notes,
    }


def build_timeline_payload(*, organization: Organization, requested_months=None, run=None, curation=False) -> dict:
    months = iter_recent_month_starts(6)
    event_queryset = organization.startup_events.order_by("month_bucket", "-investor_importance", "title")
    metric_queryset = organization.startup_metric_observations.order_by("period_month", "metric_key")

    from startup_updates.activity_scope import run_activity_period
    narrative = run_activity_period(run.run_request or {}) if run else None
    if requested_months:
        event_queryset = event_queryset.filter(month_bucket__in=requested_months)
        metric_queryset = metric_queryset.filter(period_month__in=requested_months)
        months = [date.fromisoformat(str(item)) for item in requested_months]
    if narrative:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(narrative["timezone"])
        start = parse_datetime(narrative["start"]).astimezone(zone).date()
        end = (parse_datetime(narrative["end"]) - timedelta(microseconds=1)).astimezone(zone).date()
        event_queryset = event_queryset.filter(run=run, event_date__gte=start, event_date__lte=end)
    grouped = {month.isoformat(): {"events": [], "metrics": []} for month in months}
    if curation:
        # These are the worker's model-input fields. Keeping raw evidence IDs
        # and provider reports in Django avoids shipping them just to discard them.
        events = event_queryset.values("id", "canonical_key", "event_type", "title", "summary",
            "event_date", "month_bucket", "sentiment", "investor_importance", "quantitative_facts",
            "confidence", "status", "needs_review")
        metrics = metric_queryset.values("id", "metric_key", "metric_name", "value_text", "value_number",
            "unit", "observed_at", "period_month", "confidence", "summary", "source_provider")
        for item in events.iterator(chunk_size=128):
            item["month_bucket"] = item["month_bucket"].isoformat()
            item["event_date"] = item["event_date"].isoformat() if item["event_date"] else None
            item["quantitative_facts"] = item["quantitative_facts"] or []
            bucket = str((run.run_request or {})["target_month"]) if narrative else item["month_bucket"]
            grouped.setdefault(bucket, {"events": [], "metrics": []})["events"].append(item)
        for item in metrics.iterator(chunk_size=128):
            item["period_month"] = item["period_month"].isoformat()
            item["observed_at"] = _serialize_datetime(item["observed_at"])
            item["value_number"] = str(item["value_number"]) if item["value_number"] is not None else None
            item["source_provider"] = item["source_provider"] or ""
            item["summary"] = item["summary"] or ""
            grouped.setdefault(item["period_month"], {"events": [], "metrics": []})["metrics"].append(item)
    else:
        for event in event_queryset.iterator(chunk_size=128):
            bucket = str((run.run_request or {})["target_month"]) if narrative else event.month_bucket.isoformat()
            grouped.setdefault(bucket, {"events": [], "metrics": []})["events"].append(_serialize_event(event))
        for metric in metric_queryset.iterator(chunk_size=128):
            bucket = metric.period_month.isoformat()
            grouped.setdefault(bucket, {"events": [], "metrics": []})["metrics"].append(_serialize_metric(metric))

    return {
        "organization_id": organization.id,
        "domain": organization.domain,
        "narrative_period": narrative,
        "months": grouped,
    }


def render_monthly_update_markdown(structured_memo: dict) -> str:
    from startup_updates.financial_history import history_export_memo
    memo = history_export_memo(structured_memo or {})
    title = str(memo.get("title") or "").strip()
    startup_overview = str(memo.get("startupOverview") or "").strip()
    topline = str(memo.get("topline") or memo.get("summary") or "").strip()
    sections = [
        ("Key numbers", memo.get("kpi_snapshot") or []),
        ("Financial overview", memo.get("financial_performance") or []),
        ("How you can help", memo.get("asks") or []),
        ("Progress", memo.get("highlights") or []),
        ("Challenges", memo.get("lowlights") or []),
        ("Other progress", memo.get("operations") or []),
        ("What we learned", memo.get("learnings") or []),
        ("Next steps", memo.get("next_30_days") or []),
    ]

    if isinstance(memo.get("progress_charts"), list):
        sections = [(heading, items) for heading, items in sections if heading != "Key numbers"]

    lines = []
    if title:
        lines.append(f"# {title}")
        lines.append("")
    if startup_overview:
        lines.append("## What we do")
        lines.append(startup_overview)
        lines.append("")
    if topline:
        lines.append("## This month")
        lines.append(topline)
        lines.append("")

    from startup_updates.financial_history import history_labels, history_payload
    financial_history = history_payload(memo.get("financial_history"))
    if financial_history:
        labels = history_labels(financial_history)
        unit = financial_history["currency"] if financial_history["shareAmounts"] else "Relative scale (peak = 100; amounts hidden)"
        lines.extend([f"## {labels['title']}", f"Six-month snapshot for {financial_history['reportingMonth'][:7]} · {unit} · {labels['source']}", ""])
        for point in financial_history["points"]:
            revenue = "Unavailable" if point["revenue"] is None else f"{point['revenue']:,.2f}"
            costs = "Unavailable" if point["costs"] is None else f"{point['costs']:,.2f}"
            current = " · This update" if point["month"] == financial_history["reportingMonth"] else ""
            coverage = f" · Partial, through {point['periodEnd']}" if point["partial"] else ""
            lines.append(f"- {point['month'][:7]}{current}: {labels['in']} {revenue}; {labels['out'].lower()} {costs}{coverage}")
        lines.append("")

    for heading, items in sections:
        lines.append(f"## {heading}")
        if items:
            for item in items:
                if isinstance(item, dict):
                    label = str(item.get("label") or item.get("name") or "").strip()
                    value = str(item.get("value") or item.get("text") or item.get("summary") or "").strip()
                    if label and value:
                        lines.append(f"- **{label}:** {value}")
                    elif value:
                        lines.append(f"- {value}")
                    elif label:
                        lines.append(f"- {label}")
                else:
                    text = str(item or "").strip()
                    if text:
                        lines.append(f"- {text}")
        else:
            lines.append("- None noted.")
        lines.append("")

    # Chart disclosure also applies to text/export consumers, not only React.
    for chart in memo.get("progress_charts") or []:
        for series in chart["series"]:
            label = str(series["label"]).replace("\n", " ")
            lines.extend([f"## {label}", f"{series['source']} · {series['unit']} · {series['timezone']}", series["definition"], ""])
            for point in series["points"]:
                value = "Unavailable" if point["value"] is None else str(point["value"])
                partial = " (partial)" if point["partial"] else ""
                lines.append(f"- {point['date'][:7]}: {value}{partial}")
            if chart["spec"].get("caption"):
                lines.append(chart["spec"]["caption"])
            lines.append("")
    return "\n".join(lines).strip() + "\n"


def _normalize_draft_similarity_text(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", value.lower())).strip()


def _draft_bullet_text(item: Any) -> str:
    if isinstance(item, dict):
        parts = [
            item.get("label"),
            item.get("name"),
            item.get("text"),
            item.get("value"),
            item.get("summary"),
        ]
        return " ".join(str(part).strip() for part in parts if str(part or "").strip())
    return str(item or "").strip()


def _draft_bullets_are_similar(existing_item: Any, incoming_item: Any) -> bool:
    existing_text = _normalize_draft_similarity_text(_draft_bullet_text(existing_item))
    incoming_text = _normalize_draft_similarity_text(_draft_bullet_text(incoming_item))
    if not existing_text or not incoming_text:
        return False
    if existing_text == incoming_text:
        return True

    existing_tokens = set(existing_text.split())
    incoming_tokens = set(incoming_text.split())
    if not existing_tokens or not incoming_tokens:
        return False

    overlap = len(existing_tokens & incoming_tokens)
    union = len(existing_tokens | incoming_tokens)
    shorter = min(len(existing_tokens), len(incoming_tokens))
    token_similarity = overlap / union if union else 0
    containment = overlap / shorter if shorter else 0
    return token_similarity >= 0.62 or (containment >= 0.8 and overlap >= 3)


def _normalize_draft_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return [item for item in value if _draft_bullet_text(item)]
    if _draft_bullet_text(value):
        return [value]
    return []


def _merge_draft_list_section(existing_items: Any, incoming_items: Any) -> tuple[list[Any], dict[str, int]]:
    merged = list(_normalize_draft_list(existing_items))
    incoming = _normalize_draft_list(incoming_items)
    refreshed_indexes: set[int] = set()
    added = 0

    for incoming_item in incoming:
        matched_index = None
        for index, existing_item in enumerate(merged):
            if index in refreshed_indexes:
                continue
            if _draft_bullets_are_similar(existing_item, incoming_item):
                matched_index = index
                break

        if matched_index is None:
            merged.append(incoming_item)
            added += 1
            continue

        merged[matched_index] = incoming_item
        refreshed_indexes.add(matched_index)

    return merged, {
        "refreshed": len(refreshed_indexes),
        "added": added,
        "preserved": max(len(_normalize_draft_list(existing_items)) - len(refreshed_indexes), 0),
    }


def _draft_metric_key(item: Any) -> str:
    if not isinstance(item, dict):
        return _normalize_draft_similarity_text(str(item or ""))
    metric_key = str(item.get("metric_key") or item.get("key") or "").strip()
    if metric_key:
        return f"metric:{metric_key.lower()}"
    return f"label:{_normalize_draft_similarity_text(str(item.get('label') or item.get('name') or ''))}"


def _merge_kpi_snapshot(existing_items: Any, incoming_items: Any) -> list[Any]:
    merged = list(existing_items or []) if isinstance(existing_items, list) else []
    index_by_key = {
        _draft_metric_key(item): index
        for index, item in enumerate(merged)
        if _draft_metric_key(item)
    }

    for incoming_item in incoming_items if isinstance(incoming_items, list) else []:
        key = _draft_metric_key(incoming_item)
        if key and key in index_by_key:
            merged[index_by_key[key]] = incoming_item
        else:
            if key:
                index_by_key[key] = len(merged)
            merged.append(incoming_item)
    return merged


def _unique_id_list(*values: Optional[list[int]]) -> list[int]:
    seen: set[int] = set()
    merged: list[int] = []
    for value in values:
        for item in value or []:
            try:
                normalized = int(item)
            except (TypeError, ValueError):
                continue
            if normalized in seen:
                continue
            seen.add(normalized)
            merged.append(normalized)
    return merged


def _draft_item_from_metric(
    metric: StartupMetricObservation,
    *,
    source_provider: str,
    labels: dict[str, str],
    merge_basis: str,
) -> dict[str, Any]:
    value_number = str(metric.value_number) if metric.value_number is not None else None
    return {
        "metric_key": metric.metric_key,
        "key": metric.metric_key,
        "label": labels.get(metric.metric_key) or metric.metric_name,
        "value": metric.value_text,
        "value_text": metric.value_text,
        "value_number": value_number,
        "unit": metric.unit,
        "source_provider": source_provider,
        "source_metric_id": metric.id,
        "source_record_ids": metric.source_record_ids or [],
        "source_metadata": {
            **(metric.source_metadata or {}),
            "draft_merge_basis": merge_basis,
        },
        "summary": metric.summary,
    }


def _merge_provider_metrics_into_structured_memo(
    *,
    organization: Organization,
    month: date,
    structured_memo: dict,
    source_provider: str,
    metric_keys: tuple[str, ...],
    labels: dict[str, str],
    merge_basis: str,
    multi_unit_note_template: str,
    evidence_metric_ids: Optional[list[int]] = None,
) -> tuple[dict, list[int]]:
    """Merge a connector's metric observations for ``month`` into the memo's kpi_snapshot."""
    month_start = _month_start(month)
    memo = dict(structured_memo or {})
    metrics = list(
        StartupMetricObservation.objects.filter(
            organization=organization,
            source_provider=source_provider,
            period_month=month_start,
            metric_key__in=metric_keys,
        )
        .order_by("metric_key", "unit", "-observed_at", "-updated_at", "-id")
    )
    if not metrics:
        return memo, evidence_metric_ids or []

    by_key: dict[str, list[StartupMetricObservation]] = {}
    for metric in metrics:
        by_key.setdefault(metric.metric_key, []).append(metric)

    items: list[dict[str, Any]] = []
    merged_metric_ids: list[int] = []
    source_notes = list(memo.get("source_notes") or []) if isinstance(memo.get("source_notes"), list) else []
    for key in metric_keys:
        key_metrics = by_key.get(key) or []
        if not key_metrics:
            continue
        units = {metric.unit for metric in key_metrics}
        if len(key_metrics) > 1 and len(units) > 1:
            note = multi_unit_note_template.format(label=labels.get(key, key))
            if note not in source_notes:
                source_notes.append(note)
            continue
        metric = key_metrics[0]
        items.append(
            _draft_item_from_metric(
                metric, source_provider=source_provider, labels=labels, merge_basis=merge_basis
            )
        )
        merged_metric_ids.append(metric.id)

    if items:
        memo["kpi_snapshot"] = _merge_kpi_snapshot(memo.get("kpi_snapshot"), items)
    if source_notes:
        memo["source_notes"] = source_notes
    return memo, _unique_id_list(evidence_metric_ids, merged_metric_ids)


def merge_xero_metrics_into_structured_memo(
    *,
    organization: Organization,
    month: date,
    structured_memo: dict,
    evidence_metric_ids: Optional[list[int]] = None,
) -> tuple[dict, list[int]]:
    return _merge_provider_metrics_into_structured_memo(
        organization=organization,
        month=month,
        structured_memo=structured_memo,
        source_provider=ExternalServiceProvider.XERO,
        metric_keys=XERO_DRAFT_METRIC_KEYS,
        labels=XERO_DRAFT_METRIC_LABELS,
        merge_basis="xero_backed_metric_observation",
        multi_unit_note_template=(
            "Xero provided multiple currencies for {label}; "
            "review source records before using a combined value."
        ),
        evidence_metric_ids=evidence_metric_ids,
    )


def merge_luma_metrics_into_structured_memo(
    *,
    organization: Organization,
    month: date,
    structured_memo: dict,
    evidence_metric_ids: Optional[list[int]] = None,
) -> tuple[dict, list[int]]:
    return _merge_provider_metrics_into_structured_memo(
        organization=organization,
        month=month,
        structured_memo=structured_memo,
        source_provider=ExternalServiceProvider.LUMA,
        metric_keys=LUMA_DRAFT_METRIC_KEYS,
        labels=LUMA_DRAFT_METRIC_LABELS,
        merge_basis="luma_backed_metric_observation",
        multi_unit_note_template=(
            "Luma provided multiple values for {label}; "
            "review source records before using a combined value."
        ),
        evidence_metric_ids=evidence_metric_ids,
    )


def _merge_groundedness_notes(existing_notes: str, incoming_notes: str, stats: dict[str, int]) -> str:
    merge_note = (
        "Regenerated and merged with existing monthly update: "
        f"{stats.get('refreshed', 0)} bullets refreshed, "
        f"{stats.get('added', 0)} added, "
        f"{stats.get('preserved', 0)} preserved."
    )
    notes: list[str] = []
    for note in (existing_notes, incoming_notes, merge_note):
        text = str(note or "").strip()
        if text and text not in notes:
            notes.append(text)
    return "\n".join(notes)


def merge_monthly_update_structured_memo(existing_memo: dict, incoming_memo: dict) -> tuple[dict, dict[str, int]]:
    existing = dict(existing_memo or {})
    incoming = dict(incoming_memo or {})
    merged: dict[str, Any] = dict(existing)
    stats = {"refreshed": 0, "added": 0, "preserved": 0}

    for key, value in incoming.items():
        if key in MERGEABLE_DRAFT_LIST_SECTIONS or key == "kpi_snapshot":
            continue
        if value in ("", None, [], {}):
            continue
        merged[key] = value

    for section in MERGEABLE_DRAFT_LIST_SECTIONS:
        merged_items, section_stats = _merge_draft_list_section(
            existing.get(section),
            incoming.get(section),
        )
        if merged_items:
            merged[section] = merged_items
        for stat_key, value in section_stats.items():
            stats[stat_key] += value

    merged["kpi_snapshot"] = _merge_kpi_snapshot(
        existing.get("kpi_snapshot"),
        incoming.get("kpi_snapshot"),
    )

    if existing.get("source_notes") or incoming.get("source_notes"):
        merged["source_notes"] = list(dict.fromkeys(
            str(item).strip()
            for item in [
                *(existing.get("source_notes") or []),
                *(incoming.get("source_notes") or []),
            ]
            if str(item or "").strip()
        ))

    return merged, stats


@transaction.atomic
def upsert_monthly_update_draft(
    *,
    organization: Organization,
    month: date,
    run: Optional[ContentFactoryRun],
    structured_memo: dict,
    model_name: str,
    status: str = MonthlyUpdateDraftStatus.DRAFT,
    groundedness_status: str = "pending",
    evidence_event_ids: Optional[list[int]] = None,
    evidence_metric_ids: Optional[list[int]] = None,
    carry_forward_event_ids: Optional[list[int]] = None,
    groundedness_notes: str = "",
    audience_visibility: Optional[list[str]] = None,
    replace: bool = False,
) -> MonthlyUpdateDraft:
    if run and (run.run_request or {}).get("update_id"):
        from startup_updates.revisions import RevisionConflict
        raise RevisionConflict("Independent updates must be saved through the revision-aware draft results endpoint.")
    month_start = _month_start(month)
    from startup_updates.update_identity import resolve_update
    from startup_updates.revisions import RevisionConflict
    existing_draft, created_draft = resolve_update(organization, month=month_start)
    if existing_draft.current_revision_id or existing_draft.published_at:
        raise RevisionConflict("Saved monthly updates must use the revision-aware draft results endpoint.")
    # On an explicit "Run again" regenerate we replace the previous run's draft
    # outright instead of merging, so stale dot points and metrics don't linger.
    # Writes that belong to the *same* run (e.g. investor + community drafts
    # submitted together) are still merged so they don't clobber each other.
    replace_existing_draft = (
        replace
        and existing_draft is not None
        and (run is None or existing_draft.run_id != run.pk)
    )
    if existing_draft is not None and not replace_existing_draft:
        structured_memo, merge_stats = merge_monthly_update_structured_memo(
            existing_draft.structured_memo or {},
            structured_memo or {},
        )
        evidence_event_ids = _unique_id_list(existing_draft.evidence_event_ids, evidence_event_ids)
        evidence_metric_ids = _unique_id_list(existing_draft.evidence_metric_ids, evidence_metric_ids)
        carry_forward_event_ids = _unique_id_list(existing_draft.carry_forward_event_ids, carry_forward_event_ids)
        groundedness_notes = _merge_groundedness_notes(
            existing_draft.groundedness_notes,
            groundedness_notes,
            merge_stats,
        )

    if audience_visibility is not None:
        visibility = normalize_audience_visibility(audience_visibility)
    elif not created_draft:
        visibility = monthly_update_visibility(existing_draft)
    else:
        visibility = _default_audience_visibility_for_monthly_update(
            organization=organization,
            run=run,
        )

    from startup_updates.update_identity import memo_with_month_identity
    structured_memo = memo_with_month_identity(existing_draft, structured_memo)
    rendered_markdown = render_monthly_update_markdown(structured_memo)
    title = existing_draft.title
    draft, _ = MonthlyUpdateDraft.objects.update_or_create(
        pk=existing_draft.pk,
        defaults={
            "run": run,
            "status": status,
            "title": title,
            "model_name": model_name or "",
            "groundedness_status": groundedness_status,
            "structured_memo": structured_memo or {},
            "rendered_markdown": rendered_markdown,
            "evidence_event_ids": evidence_event_ids or [],
            "evidence_metric_ids": evidence_metric_ids or [],
            "carry_forward_event_ids": carry_forward_event_ids or [],
            "groundedness_notes": groundedness_notes or "",
            "audience_visibility": visibility,
        },
    )
    return draft
