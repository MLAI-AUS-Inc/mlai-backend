"""Canonical evidence and exact-content approval for monthly updates."""
from __future__ import annotations

import copy
from datetime import timedelta
from itertools import chain
from django.db import transaction
from django.db.models import Case, F, JSONField, Max, When
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, ValidationError

from startup_updates.evidence_contract import (
    REVENUE_DEFINITION, content_hash, financial_snapshot_from_metrics,
    health_assessment, reporting_period, render_metric_claims,
)
from startup_updates.models import (
    MonthlyEvidenceSnapshot, MonthlyUpdateApproval, MonthlyUpdateDraft,
    MonthlyUpdateRevision, StartupEvent, StartupMetricObservation, StartupProfile,
)
from startup_updates.review_policy import has_narrative


class RevisionConflict(APIException):
    status_code = 409
    default_detail = "This update changed. Reload and review the latest revision."


class PulseConflict(RevisionConflict):
    """A 409 with a stable ``code`` beside the founder sentence.

    Apps map the code to one sentence and one action instead of showing a
    generic "this changed" for every conflict. Codes: ``pulse_run_in_progress``,
    ``pulse_inputs_changed``, ``pulse_draft_changed``, ``pulse_queue_full``,
    ``pulse_resume_unavailable``.
    """

    def __init__(self, detail=None, code="pulse_conflict"):
        super().__init__({"detail": detail or self.default_detail, "code": code})


class EmptyUpdate(APIException):
    """A string detail, unlike ValidationError's list, reaches the founder verbatim."""
    status_code = 400
    default_code = "empty_update"
    default_detail = "Write at least one section of your update before publishing."


def _prior_history_inputs(organization, month):
    """Stream only the KPI inputs for the months that can appear on the chart."""
    from vibe_raising.metric_history import DEFAULT_METRIC_HISTORY_MONTHS

    def revision_value(field):
        return Case(
            When(published_revision__isnull=False, then=F(f"published_revision__{field}")),
            default=F(f"current_revision__{field}"), output_field=JSONField(),
        )

    rows = MonthlyUpdateDraft.objects.filter(organization=organization, month__lt=month).exclude(
        published_revision__isnull=True, current_revision__isnull=True,
    ).annotate(
        legacy=revision_value("snapshot__payload__legacy_unverified"),
        kpis=revision_value("structured_memo__kpi_snapshot"),
        cutoff=revision_value("structured_memo__reporting_period__cutoff"),
    ).order_by("-month", "-first_published_at", "-id").values_list("month", "legacy", "kpis", "cutoff")
    last_month = None
    count = 1  # The month being captured supplies the last chart point.
    for prior_month, legacy, kpis, cutoff in rows.iterator(chunk_size=32):
        if legacy:
            continue
        if prior_month != last_month:
            if count == DEFAULT_METRIC_HISTORY_MONTHS:
                break
            last_month = prior_month
            count += 1
        yield prior_month, {"kpi_snapshot": kpis, "reporting_period": {"cutoff": cutoff}}


def _select_metric_observations(observations, currency, pins, run_id):
    """Keep one usable, newest observation per KPI as rows stream in date order."""
    from startup_updates.connection_scope import metric_in_scope

    selected = {}
    xero_revenue_seen = False
    money = {"revenue", "monthlyCosts", "netProfitLoss", "operatingExpenses", "costOfSales"}
    for item in observations:
        key = item.metric_key
        if key in selected and (key != "revenue" or xero_revenue_seen):
            continue
        if not metric_in_scope(item, pins, run_id=run_id):
            continue
        if key == "revenue":
            metadata = item.source_metadata or {}
            if item.source_provider == "xero" and metadata.get("source_metric") == "xero_profit_and_loss_revenue":
                # Existing precedence prefers an authoritative Xero observation
                # even when a Stripe receipt is newer. A currency mismatch is a gap.
                if not xero_revenue_seen:
                    selected.pop(key, None)
                    xero_revenue_seen = True
            elif (xero_revenue_seen or key in selected or item.source_provider != "financial"
                  or metadata.get("definition_version") != 2 or metadata.get("basis") != "paid_stripe_invoice_sales_excluding_tax"):
                continue
        if key in money and item.unit != currency:
            continue
        if key not in money and item.unit and item.unit not in {currency, "count", "ratio", "months", "%"}:
            continue
        selected[key] = item
    return selected


@transaction.atomic
def capture_snapshot(organization, month, *, run=None, manual_metrics=None, base_snapshot=None):
    profile, _ = StartupProfile.objects.get_or_create(organization=organization)
    try:
        request = (run.run_request or {}) if run else {}
        config = request.get("reporting_config")
        if isinstance(config, dict):
            profile = copy.copy(profile)
            profile.default_currency = config["currency"]
            profile.reporting_timezone = config["timezone"]
            profile.kpi_definitions = copy.deepcopy(config["kpi_definitions"])
            profile.reporting_config_version = config["config_version"]
        zone = request.get("reporting_timezone") or profile.reporting_timezone
        window_end = request.get("financial_cutoff") or request.get("backfill_window_end")
        if base_snapshot is not None:
            period = copy.deepcopy(base_snapshot.payload["period"])
        elif window_end:
            cutoff = parse_datetime(str(window_end))
            if cutoff is None or timezone.is_naive(cutoff):
                raise ValueError("The source cutoff must be a valid timestamp with a timezone.")
            # Source windows include their final instant; snapshot cutoffs are
            # exclusive. A delayed or resumed run must retain its original MTD.
            period = reporting_period(month, zone, as_of=cutoff + timedelta(microseconds=1))
        else:
            period = reporting_period(month, zone)
    except (ValueError, KeyError) as exc:
        raise ValidationError(str(exc)) from exc
    definitions = [REVENUE_DEFINITION, *[item for item in profile.kpi_definitions if isinstance(item, dict) and item.get("key") != "revenue"]]
    keys = {"revenue", "monthlyCosts"}
    keys.update(StartupMetricObservation.objects.filter(organization=organization, period_month=month).order_by().values_list("metric_key", flat=True).distinct())
    keys.difference_update({"mrr", "arr", "burnRate", "runway", "invoiceRevenue", "cashCollected", "cashIn", "cashOut"})
    keys.update(str(item.get("key") or item.get("metric_key")) for item in definitions)
    observations = StartupMetricObservation.objects.filter(
        organization=organization, period_month=month, metric_key__in=keys,
    ).order_by("-observed_at", "-id")
    if run is not None:
        from startup_updates.preflight import effective_input_sources
        # A tool left out of this run (needs reconnecting, unavailable) must not
        # contribute older figures to the draft either.
        sources = set(effective_input_sources(run.run_request, run.result))
        if (run.run_request or {}).get("input_sources"):
            providers = sources | ({"financial"} if "stripe" in sources else set())
            observations = observations.filter(source_provider__in=providers)
    selected = _select_metric_observations(
        observations.iterator(chunk_size=32), profile.default_currency,
        request.get("source_connection_pins"), run.pk if run else None,
    ) if base_snapshot is None else {}
    definitions_by_key = {item.get("key"): item for item in definitions}
    metrics = []
    for key in sorted(keys):
        observation = selected.get(key)
        metrics.append({
            "key": key, "label": "Revenue" if key == "revenue" else (observation.metric_name if observation else definitions_by_key.get(key, {}).get("label", key)),
            "value": str(observation.value_number) if observation and observation.value_number is not None else None,
            "display_value": (observation.value_text or (f"{observation.unit} {observation.value_number}".strip() if observation.value_number is not None else None)) if observation else None,
            "unit": observation.unit if observation else "",
            "quality": ("partial" if observation.source_provider == "financial" else "founder_asserted" if observation.source_provider == "founder_progress" else "source_reported" if observation.source_provider in {"xero", "stripe", "google_analytics", "luma"} else "model_extracted") if observation and observation.value_number is not None else "unknown",
            "observation_id": observation.id if observation else None,
            "observed_at": observation.observed_at.isoformat() if observation and observation.observed_at else None,
            "source_provider": observation.source_provider if observation else None,
            "source_record_ids": observation.source_record_ids if observation else [],
            "metadata": copy.deepcopy(observation.source_metadata) if observation else {},
        })
    if base_snapshot is not None:
        metrics = copy.deepcopy(base_snapshot.payload["metrics"])
    for key, value in (manual_metrics or {}).items():
        if value is None or not str(value).strip():
            metrics = [item for item in metrics if item["key"] != key]
            continue
        # Founder assertions are explicit evidence, not silently provider-verified.
        metrics = [item for item in metrics if item["key"] != key]
        from startup_updates.evidence_contract import decimal_value
        number = decimal_value(str(value).replace(",", ""))
        unit = profile.default_currency if key in {"revenue", "monthlyCosts"} else str(definitions_by_key.get(key, {}).get("unit") or "")
        metrics.append({"key": key, "label": "Revenue" if key == "revenue" else definitions_by_key.get(key, {}).get("label", key), "value": str(number) if number is not None else None, "display_value": str(value), "unit": unit, "quality": "founder_asserted", "source_provider": "founder", "observed_at": timezone.now().isoformat()})
    payload = financial_snapshot_from_metrics(period, metrics, definitions)
    payload.pop("hash", None)
    payload["organization_id"] = organization.pk
    # This small context survives the worker's removal of the larger, deduplicated
    # startup_context. Both writer and verifier use this frozen description.
    background = request.get("startup_context") or {}
    payload["startup"] = {
        "id": organization.pk, "name": background.get("company_name", organization.name),
        "stage": background.get("stage", profile.stage),
        "description": background.get("short_description", profile.short_description),
        "short_description": background.get("short_description", profile.short_description),
        "problem_solved": background.get("problem_solved", getattr(profile, "problem_solved", "")),
        "target_audience": background.get("target_audience", getattr(profile, "target_audience", "")),
    }
    if run is not None and "startup_overview" in request:
        payload["startup"]["startup_overview"] = request["startup_overview"]
    payload["config_version"] = profile.reporting_config_version
    payload["source_providers"] = sorted(set((run.run_request or {}).get("input_sources", [])) | {item.get("source_provider") for item in metrics if item.get("source_provider")}) if run else sorted({item.get("source_provider") for item in metrics if item.get("source_provider")})
    from startup_updates.services import build_monthly_financial_snapshot
    chart_sources = None
    if run and (run.run_request or {}).get("input_sources"):
        chart_sources = ({"xero"} if "xero" in sources else set()) | ({"financial"} if "stripe" in sources else set())
    payload["charts"] = copy.deepcopy(base_snapshot.payload.get("charts", {})) if base_snapshot else build_monthly_financial_snapshot(organization=organization, target_month=month, source_providers=chart_sources, connection_pins=request.get("source_connection_pins"))
    # A manual change must affect charts as well as cards. Unparseable assertions produce gaps.
    from startup_updates.evidence_contract import decimal_value
    if not payload.get("charts") and manual_metrics and any(
        item["key"] in {"revenue", "monthlyCosts"} and decimal_value(item.get("value")) is not None for item in metrics
    ):
        payload["charts"] = {
            "schema_version": 2, "target_month": month.isoformat(), "as_of_date": period["cutoff"][:10],
            "currency": profile.default_currency, "performance": [{"month": month.isoformat()}],
            "revenue_mix": [], "event_contribution": [], "overhead": [],
            "data_quality": {"warnings": ["Founder-entered values require source confirmation."], "calculation_basis": "Founder assertions"},
        }
    # Nonfinancial edits retain the entire frozen chart, including net and unknown gaps.
    from startup_updates.founder_metrics import FINANCIAL_KEYS
    if not base_snapshot or FINANCIAL_KEYS.intersection(manual_metrics or {}):
        for point in (payload.get("charts") or {}).get("performance", []):
            if point["month"] == month.isoformat():
                for key, field in (("revenue", "income"), ("monthlyCosts", "expenses")):
                    metric = next((item for item in metrics if item["key"] == key), None)
                    value = decimal_value(metric.get("value")) if metric else None
                    point[field] = float(value) if value is not None else None
                net = next((item for item in metrics if item["key"] == "netProfitLoss"), None)
                amount = decimal_value(net.get("value")) if net else None
                point["net"] = float(amount) if amount is not None and not ({"revenue", "monthlyCosts", "netProfitLoss"} & set(manual_metrics or {})) else None
                point["is_partial"] = period["is_partial"]
    from startup_updates.activity_scope import run_activity_period
    narrative = run_activity_period(run.run_request or {}) if run else None
    payload["narrative_period"] = copy.deepcopy(narrative)
    if run:
        payload["source_period_contract"] = (run.run_request or {}).get("source_period_contract")
    events = StartupEvent.objects.filter(organization=organization, month_bucket=month)
    if narrative:
        zone = __import__("zoneinfo").ZoneInfo(narrative["timezone"])
        start = parse_datetime(narrative["start"]).astimezone(zone)
        end = (parse_datetime(narrative["end"]) - timedelta(microseconds=1)).astimezone(zone)
        # Extracted event dates have day precision. The frozen source window retains exact boundaries.
        events = events.filter(event_date__gte=start.date(), event_date__lte=end.date())
    else:
        events = events.filter(month_bucket=month)
    if run is not None:
        from startup_updates.api_views import _iter_run_result_candidates
        approved = {int(item["event_id"]) for item in _iter_run_result_candidates(run)
            if item.get("event_id") and item.get("founder_status") in {"approved", "auto_approved"}}
        events = events.filter(run=run)
        payload["editorial_event_ids"] = sorted(approved)
    def frozen_events():
        fields = ("id", "title", "summary", "event_date", "status", "evidence_message_ids", "evidence_attachment_ids",
                  "quantitative_facts", "source_thread_ids", "needs_review", "confidence")
        for event in events.order_by("id").values(*fields).iterator(chunk_size=8):
            if event["event_date"]:
                event["event_date"] = event["event_date"].isoformat()
            yield event

    paged_capture = base_snapshot is None and request.get("source_receipt_storage_version") == 2
    payload["events"] = [] if paged_capture or base_snapshot is not None else list(frozen_events())
    from startup_updates.source_evidence import frozen_manual_sources, hoist_startup_context, EXTRACTION_VERSION
    payload["extraction_version"] = EXTRACTION_VERSION
    from startup_updates import monthly_snapshot_archive as archive
    inline = (run.result or {}).get("source_evidence", {}) if run else {}
    fallback = request.get("startup_context")
    archive_receipts = None
    if paged_capture:
        def all_receipts():
            return archive.run_receipts(run, inline)
        hoist, payload["startup_context"] = archive.receipt_context(all_receipts(), fallback)
        payload["source_evidence"] = {}
        archive_receipts = archive.normalize_receipts(all_receipts(), hoist)
        warning_receipts = (value for _, value in all_receipts())
    else:
        payload["source_evidence"], payload["startup_context"] = hoist_startup_context(inline, fallback=fallback)
        warning_receipts = payload["source_evidence"].values()
    documents = None
    document_warnings = ()
    if archive_receipts is not None:
        from startup_updates.source_evidence import frozen_document_inputs
        payload["manual_sources"], documents, document_warnings = frozen_document_inputs(organization, run)
    else:
        payload["manual_sources"] = copy.deepcopy(base_snapshot.payload.get("manual_sources") or {}) if base_snapshot else (frozen_manual_sources(organization, run) if run else {"summary": "", "documents": []})
    external = (run.run_request or {}).get("external_context", {}) if run else {}
    payload["source_coverage"] = {key: {field: copy.deepcopy(value[field]) for field in ("warnings", "index_partial", "needs_review", "pages_indexed") if field in value}
        for key, value in external.items() if isinstance(value, dict)}
    evidence_warnings = set()
    omitted_warnings = False
    def remember_warning(message):
        nonlocal omitted_warnings
        if archive_receipts is not None and len(evidence_warnings) >= 64 and message not in evidence_warnings:
            omitted_warnings = True
        else:
            evidence_warnings.add(message)

    for receipt in warning_receipts:
        bundle = receipt.get("bundle", {})
        if bundle.get("temporal_warning"):
            remember_warning(bundle["temporal_warning"])
        for attachment in bundle.get("attachments", []):
            if attachment.get("extraction_status") != "processed":
                remember_warning(f"Attachment {attachment.get('filename', '')}: text is unavailable; review the original source.")
    for message in sorted(document_warnings):
        remember_warning(message)
    for document in payload["manual_sources"].get("documents", []):
        if document.get("status") != "processed" or "OCR" in document.get("parse_notes", ""):
            remember_warning(f"{document['filename']}: {document.get('parse_notes') or 'text unavailable'}")
    if omitted_warnings:
        evidence_warnings.add("Additional source warnings are recorded with the original evidence.")
    payload["source_coverage"]["evidence"] = {"warnings": sorted(evidence_warnings)}
    warnings = [warning for coverage in payload["source_coverage"].values() for warning in coverage.get("warnings", [])]
    # A founder amendment can refer to an earlier observation. Fetch just
    # those IDs when checking provenance, never all observations in the month.
    source_run_ids = {item.pk: item.run_id for item in selected.values()}
    if base_snapshot is not None and run:
        observation_ids = [item["observation_id"] for item in metrics if item.get("observation_id")]
        source_run_ids = dict(observations.filter(pk__in=observation_ids).values_list("pk", "run_id"))
    for metric in metrics:
        metadata = metric.get("metadata") or {}
        if metric.get("source_provider") == "financial" and run and not (run.run_request or {}).get("source_evidence_refreshed", {}).get("stripe_complete"):
            metric["quality"] = "stale"
            metric["reason"] = "Stripe did not complete a fresh sync for this reporting run."
        if metric.get("source_provider") == "xero" and run:
            # A cached point remains visible but cannot masquerade as refreshed.
            if not metadata.get("report_hash") or any("unavailable for " + month.isoformat() in str(warning) or "currency could not be verified" in str(warning) for warning in warnings):
                metric["quality"] = "stale"
                metric["reason"] = "Xero evidence was not refreshed for this reporting period."
        if metric.get("source_provider") in {"gmail", "notion", "slack", "linear"} and run:
            observation_id = metric.get("observation_id")
            if observation_id in source_run_ids and source_run_ids[observation_id] != run.pk:
                metric["quality"] = "stale"
                metric["reason"] = "This metric predates the current extraction contract; confirm its definition and period."
    payload["metrics"] = metrics
    if payload.get("charts"):
        payload["charts"]["data_quality"]["warnings"].extend(warnings)
    from vibe_raising.metric_history import build_metric_history
    current_memo = {"kpi_snapshot": [{"metric_key": item["key"], "value": item.get("display_value"), "value_number": item.get("value"), "unit": item.get("unit"), "label": item["label"], "snapshot_id": "captured"} for item in metrics]}
    payload["metric_history"] = build_metric_history(chain(_prior_history_inputs(organization, month), [(month, current_memo)]))
    if base_snapshot is not None:
        payload["amended_at"] = timezone.now().isoformat()
        for field in ("events", "startup", "period", "definitions", "config_version", "source_providers", "manual_sources", "source_evidence", "startup_context", "source_coverage", "extraction_version", "editorial_event_ids", "narrative_period"):
            payload[field] = copy.deepcopy(base_snapshot.payload.get(field))
    return archive.freeze(organization, month, payload, receipts=archive_receipts, documents=documents,
                          events=frozen_events() if paged_capture else None, base_snapshot=base_snapshot)


def revision_payload(revision, *, include_evidence=True):
    from startup_updates.monthly_snapshot_archive import logical_payload
    evidence = copy.deepcopy(logical_payload(revision.snapshot)) if include_evidence else None
    if evidence is not None and isinstance((revision.structured_memo or {}).get("financial_history"), dict):
        from startup_updates.financial_history import history_review_evidence
        # This server-resolved input is private review context. Missing legacy or
        # invalid references stay explicit so workers cannot use newer evidence.
        evidence["financial_history_evidence"] = history_review_evidence(revision)
    return {
        "revisionId": revision.pk, "revision": revision.number,
        "revisionHash": revision.content_hash, "snapshotId": revision.snapshot_id,
        "evidenceSnapshot": evidence,
        "audience": revision.audience,
    }


DRAFT_RECEIPT_VERSION = 3


def saved_revision_reference(revision):
    """Return immutable identity fields without serializing the evidence."""
    return {
        "receiptVersion": DRAFT_RECEIPT_VERSION,
        "organizationId": revision.snapshot.organization_id,
        "updateId": revision.draft_id,
        "month": revision.snapshot.month.isoformat(),
        "revisionId": revision.pk,
        "revision": revision.number,
        "revisionHash": revision.content_hash,
        "snapshotId": revision.snapshot_id,
        "snapshotHash": revision.snapshot.content_hash,
        "audience": revision.audience,
    }


def worker_revision_payload(revision, *, version=1):
    """Return negotiated worker evidence without changing the immutable snapshot."""
    if version == 1:
        return revision_payload(revision)
    if version != 2:
        raise ValueError("Unsupported worker receipt version.")
    from startup_updates.financial_history import history_review_evidence
    from startup_updates.monthly_snapshot_archive import logical_payload
    evidence = logical_payload(revision.snapshot)
    proof = evidence.get("financial_history_evidence")
    if isinstance((revision.structured_memo or {}).get("financial_history"), dict):
        proof = history_review_evidence(revision)
    return {
        **saved_revision_reference(revision), "receiptVersion": version,
        "evidenceSnapshot": copy.deepcopy(evidence),
        "reviewContext": {"financialHistoryEvidence": proof},
    }


def frozen_memo(draft, *, published=False):
    revision = draft.published_revision if published else draft.current_revision
    memo = copy.deepcopy(revision.structured_memo if revision else draft.structured_memo or {})
    if isinstance(memo.get("financial_history"), dict):
        # Charts follow the startup's current cash/accrual and Stripe settings.
        from startup_updates.financial_history import reader_history
        memo["financial_history"] = reader_history(memo["financial_history"],
            organization_id=draft.organization_id, month=draft.month)
    return memo


@transaction.atomic
def save_revision(draft, memo, *, snapshot, audience="private", expected_revision=None, require_match=True, validation=None, financial_history_snapshot=None):
    if audience not in {"private", "community", "public"}:
        raise ValidationError("Choose private, community, or public visibility.")
    draft = MonthlyUpdateDraft.objects.select_for_update().get(pk=draft.pk)
    if snapshot.organization_id != draft.organization_id or snapshot.month != draft.month:
        raise ValidationError("The evidence snapshot belongs to a different startup or period.")
    if financial_history_snapshot is not None and (financial_history_snapshot.organization_id != draft.organization_id
            or financial_history_snapshot.month != draft.month):
        raise ValidationError("The financial chart evidence belongs to a different startup or period.")
    current = draft.current_revision
    if require_match and (str(expected_revision or "") != str(current.pk if current else "")):
        raise RevisionConflict()
    if draft.published_at and not draft.published_revision_id:
        # Preserve historical publication verbatim on the first edit. This is
        # archival evidence only: no fresh provider values or approval are implied.
        legacy_memo = copy.deepcopy(draft.structured_memo or {})
        legacy_memo.setdefault("update_date", None)
        legacy_payload = {"legacy_unverified": True, "organization_id": draft.organization_id,
            "month": draft.month.isoformat(), "metrics": [], "events": [],
            "published_memo": legacy_memo}
        legacy_snapshot, _ = MonthlyEvidenceSnapshot.objects.get_or_create(
            organization=draft.organization, content_hash=content_hash(legacy_payload),
            defaults={"month": draft.month, "payload": legacy_payload})
        legacy_revision = MonthlyUpdateRevision.objects.create(
            draft=draft, snapshot=legacy_snapshot,
            number=(draft.revisions.aggregate(n=Max("number"))["n"] or 0) + 1,
            audience="public" if "public" in draft.audience_visibility else "community" if "community" in draft.audience_visibility else "private",
            structured_memo=legacy_memo, rendered_markdown=draft.rendered_markdown,
            content_hash=content_hash({"legacy_memo": legacy_memo, "snapshot": legacy_snapshot.content_hash}),
            validation={"legacy_unverified": True})
        draft.published_revision = legacy_revision
        draft.save(update_fields=["published_revision"])
    from startup_updates.update_identity import memo_with_month_identity
    # Identity metadata is owned by the server and survives manual/generation edits.
    memo = memo_with_month_identity(draft, copy.deepcopy(memo))
    from startup_updates.cover_images import retain_cover_image
    previous_memo = current.structured_memo if current else draft.structured_memo or {}
    memo = retain_cover_image(memo, previous_memo)
    # Omission by an older client preserves reviewed text; explicit blank clears.
    # Never replace a saved overview with the current company profile on reads.
    if "startupOverview" not in memo and "startupOverview" in previous_memo:
        memo["startupOverview"] = previous_memo["startupOverview"]
    # A founder's custom title survives generation and saves that omit it.
    if "custom_title" not in memo and "custom_title" in previous_memo:
        memo["custom_title"] = previous_memo["custom_title"]
    from startup_updates.covers import inherit_cover
    try:
        memo = inherit_cover(copy.deepcopy(memo), current.structured_memo if current else (draft.structured_memo or {}), draft.organization_id)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    from vibe_raising.progress import charts_for_revision
    progress_charts = charts_for_revision(draft, memo, current)
    if progress_charts is not None:
        memo["progress_charts"] = progress_charts
    from startup_updates.financial_history import FinancialHistoryError, history_for_revision
    try:
        financial_history = history_for_revision(draft, memo, current, snapshot,
            captured_at=timezone.now().isoformat(), financial_history_snapshot=financial_history_snapshot)
    except FinancialHistoryError as exc:
        raise ValidationError({"financialHistorySelection": str(exc)}) from exc
    if financial_history is not None:
        memo["financial_history"] = financial_history
    try:
        memo = render_metric_claims(memo, snapshot.payload["metrics"])
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    selected_keys = {item.get("metric_key") for item in memo.get("kpi_snapshot", [])}
    # The snapshot supplies all metric displays. No read-time provider enrichment.
    memo["kpi_snapshot"] = [
        {"metric_key": item["key"], "label": item["label"], "value": item["display_value"], "value_number": item.get("value"), "unit": item.get("unit", ""), "quality": item.get("quality"), "source_provider": item.get("source_provider"), "basis": (item.get("metadata") or {}).get("basis") or (item.get("metadata") or {}).get("source_metric"), "limitations": (item.get("metadata") or {}).get("limitations", []), "snapshot_id": snapshot.pk}
        for item in snapshot.payload["metrics"] if item.get("display_value") is not None
    ]
    if audience in {"community", "public"}:
        config = memo.get("display_config") or {}
        if "full_metric_keys" in config:
            selected_keys &= set(config["full_metric_keys"])
        memo["kpi_snapshot"] = [item for item in memo["kpi_snapshot"] if item["metric_key"] in selected_keys]
    memo["metric_history"] = {key: value for key, value in copy.deepcopy(snapshot.payload.get("metric_history", {})).items() if audience == "private" or key in selected_keys}
    memo["financial_snapshot"] = copy.deepcopy(snapshot.payload.get("charts")) if audience == "private" else None
    memo["_audience_visibility"] = [audience if audience in {"community", "public"} else "just_me"]
    memo["reporting_period"] = copy.deepcopy(snapshot.payload.get("period"))
    memo["update_date"] = draft.update_date.isoformat() if draft.update_date else None
    memo["narrative_period"] = copy.deepcopy(snapshot.payload.get("narrative_period") or (current.structured_memo.get("narrative_period") if current else None))
    memo["evidence_warnings"] = sorted({str(warning) for source in snapshot.payload.get("source_coverage", {}).values() for warning in source.get("warnings", [])}) if audience == "private" else []
    memo["evidence_snapshot_id"] = snapshot.pk
    memo["evidence_snapshot_hash"] = snapshot.content_hash
    from startup_updates.services import render_monthly_update_markdown
    from startup_updates.financial_history import reader_history
    rendered = render_monthly_update_markdown({**memo, "financial_history": reader_history(
        memo.get("financial_history"), organization_id=draft.organization_id, month=draft.month)})
    digest = content_hash({"memo": memo, "snapshot": snapshot.content_hash, "audience": audience})
    if current and current.content_hash == digest:
        return current
    if validation is None:
        validation = (
            current.validation
            if current and current.validation.get("groundedness_status") in {"failed", "needs_review", "pending"}
            else {"groundedness_status": "pending"}
        )
    revision = MonthlyUpdateRevision.objects.create(
        draft=draft, snapshot=snapshot,
        number=(draft.revisions.aggregate(n=Max("number"))["n"] or 0) + 1,
        audience=audience, content_hash=digest,
        structured_memo=memo, rendered_markdown=rendered,
        validation=copy.deepcopy(validation),
    )
    # Compatibility fields mirror only the current private working copy.
    draft.current_revision = revision
    draft.structured_memo = memo
    draft.rendered_markdown = rendered
    from startup_updates.monthly_snapshot_archive import event_ids
    draft.evidence_event_ids = event_ids(snapshot)
    draft.evidence_metric_ids = [item["observation_id"] for item in snapshot.payload["metrics"] if item.get("observation_id")]
    draft.carry_forward_event_ids = []
    draft.groundedness_status = "pending"
    draft.status = "draft"
    draft.save(update_fields=["current_revision", "structured_memo", "rendered_markdown", "groundedness_status", "status", "evidence_event_ids", "evidence_metric_ids", "carry_forward_event_ids", "updated_at"])
    return revision


@transaction.atomic
def approve_and_publish(draft, *, actor, revision_id, revision_hash, audience_visibility, reviewed_agent_claims=False):
    draft = MonthlyUpdateDraft.objects.select_for_update().get(pk=draft.pk)
    revision = draft.current_revision
    if not revision or str(revision.pk) != str(revision_id) or revision.content_hash != revision_hash:
        raise RevisionConflict()
    if audience_visibility != revision.structured_memo.get("_audience_visibility"):
        raise RevisionConflict("Disclosure changed. Save and review a new revision.")
    agent_reviewed = (reviewed_agent_claims is True
        and revision.validation.get("groundedness_status") == "needs_review"
        and revision.validation.get("provenance") == "agent_supplied"
        and revision.validation.get("source_verification") == "unverified_external_agent"
        and (revision.structured_memo.get("_agent_provenance") or {}).get("kind") == "agent_supplied")
    if revision.validation.get("groundedness_status") not in {"passed", "founder_asserted"} and not agent_reviewed:
        raise ValidationError("Resolve the evidence review before publishing.")
    if not has_narrative(revision.structured_memo):
        # Approval publishes the update and unlocks Pulse points and the coworking discount.
        raise EmptyUpdate()
    period = (revision.snapshot.payload or {}).get("period") or {}
    try:
        reporting_period(draft.month, period.get("timezone") or "UTC", as_of=timezone.now())
    except (ValueError, KeyError) as exc:
        raise ValidationError(str(exc)) from exc
    # Carry the old benefit through the first revision-aware edit of a legacy
    # publication. The immutable first-approval anchor still controls expiry.
    legacy_benefit = bool(draft.published_at) and not MonthlyUpdateApproval.objects.filter(
        revision__draft=draft,
    ).exists()
    approval, created = MonthlyUpdateApproval.objects.get_or_create(
        revision=revision,
        defaults={"actor": actor, "content_hash": revision_hash,
            "audience_visibility": audience_visibility, "requires_shared_update": not legacy_benefit},
    )
    if not created and (approval.content_hash != revision_hash or approval.audience_visibility != audience_visibility):
        raise RevisionConflict("Disclosure changed. Create and review a new revision.")
    previous_published_id = draft.published_revision_id
    previous_published_at = draft.published_at
    first_approved_at = timezone.now()
    if not draft.published_at:
        # Generation can mark a draft READY before the founder approves it.
        draft.ready_at = first_approved_at
    elif draft.ready_at is None:
        draft.ready_at = draft.first_published_at or draft.published_at
    draft.published_revision = revision
    draft.audience_visibility = audience_visibility
    draft.published_at = first_approved_at if previous_published_id != revision.pk or not draft.published_at else draft.published_at
    draft.first_published_at = draft.first_published_at or previous_published_at or draft.published_at
    draft.status = "ready"
    draft.run = None  # A cancelled worker cannot delete an explicitly approved publication.
    draft.save(update_fields=["published_revision", "audience_visibility", "published_at", "first_published_at", "ready_at", "status", "run", "updated_at"])
    return draft
