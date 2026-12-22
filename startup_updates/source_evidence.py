"""Reusable reporting extraction receipts stored in the existing durable run JSON.

A receipt pins the source bytes, period, profile and extraction contract. It is
private evidence, not publication content. Old unversioned extraction is never a
cache hit. No mutable provider rows are re-read by a saved revision.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime
from django.core.serializers.json import DjangoJSONEncoder
from django.utils.dateparse import parse_datetime
from startup_updates.evidence_contract import content_hash
from startup_updates import receipt_rows

EXTRACTION_VERSION = "reporting-2026-09-10-astra-v1"


def json_value(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


def classification_version(run, classifier_policy=None):
    request = run.run_request or {}
    # Preserve the original cache key for old workers and their in-flight submissions.
    return content_hash({"version": EXTRACTION_VERSION, "context": json_value(request.get("startup_context", {})),
        **({"classifier_policy": classifier_policy} if classifier_policy else {}),
        "period": {key: request.get(key) for key in ("backfill_window_start", "backfill_window_end", "draft_months", "reporting_timezone")}})


def period_gmail_bundle(thread, *, start, end, attachments):
    messages = []
    excluded = 0
    for item in thread.message_payloads or []:
        timestamp = parse_datetime(str(item.get("internal_date") or ""))
        if timestamp is None or (start is not None and timestamp < start) or (end is not None and timestamp > end):
            excluded += 1
            continue
        messages.append(copy.deepcopy(item))
    message_ids = [str(item.get("message_id")) for item in messages if item.get("message_id")]
    return {
        "gmail_thread_id": thread.gmail_thread_id,
        "source_message_ids": message_ids, "source_message_count": len(messages),
        "cleaned_text": "\n\n".join(str(item.get("cleaned_text") or "") for item in messages),
        "message_payloads": messages, "attachments": attachments,
        "participant_summary": {"subjects": list(dict.fromkeys(item.get("subject", "") for item in messages))},
        "omitted_message_count": 0,
        "compression_notes": [f"Excluded {excluded} messages outside the reporting window."] if excluded else [],
        "reporting_window": {"start": start.isoformat() if start else None, "end": end.isoformat() if end else None},
    }


def source_receipt(run, provider, source_id, bundle):
    request = run.run_request or {}
    payload = {"version": EXTRACTION_VERSION, "provider": provider, "source_id": source_id,
        "period": {key: request.get(key) for key in ("start_date", "end_date", "backfill_window_start", "backfill_window_end", "draft_months")},
        "startup_context": request.get("startup_context", {}), "bundle": json_value(bundle)}
    for attachment in payload["bundle"].get("attachments", []):
        binary = attachment.pop("raw_content_base64", None)
        if binary:
            attachment["binary_hash"] = content_hash({"base64": binary})
    fingerprint_payload = copy.deepcopy(payload)
    for attachment in fingerprint_payload["bundle"].get("attachments", []):
        for field in ("extracted_text", "extraction_status", "parse_notes", "last_error", "metadata"):
            attachment.pop(field, None)
    receipt = {key: value for key, value in payload.items() if key != "startup_context"}
    receipt["startup_context_hash"] = content_hash(json_value(payload["startup_context"]))
    receipt["fingerprint"] = content_hash(fingerprint_payload)
    return receipt


def hoist_startup_context(receipts, *, fallback=None):
    """Keep identical receipt contexts once, without dropping distinct values.

    Legacy receipts may still contain the full context. Only normalize them
    when every retained copy agrees; extraction fingerprints are untouched.
    """
    contexts = {
        json.dumps(receipt["startup_context"], sort_keys=True)
        for receipt in receipts.values() if "startup_context" in receipt
    }
    if len(contexts) > 1:
        return receipts, None
    hoisted = json.loads(next(iter(contexts))) if contexts else copy.deepcopy(fallback)
    normalized = {}
    for key, receipt in receipts.items():
        receipt = copy.deepcopy(receipt)
        if "startup_context" in receipt:
            context = receipt.pop("startup_context")
            receipt.setdefault("startup_context_hash", content_hash(context))
        normalized[key] = receipt
    return normalized, hoisted


def _legacy_cached_receipt(run, key, fingerprint, *, after_id=None):
    """Keep the original lookup, optionally checking only newer origin runs."""
    from workflow_runs.models import ContentFactoryRun
    from django.db.models.fields.json import KeyTransform
    candidates = ContentFactoryRun.objects.filter(organization_id=run.organization_id, workflow=run.workflow).exclude(pk=run.pk).exclude(status="cancelled")
    if after_id is not None:
        candidates = candidates.filter(id__gt=after_id)
    return candidates.annotate(
        reporting_receipt=KeyTransform(key, KeyTransform("source_evidence", "result")),
    ).filter(reporting_receipt__fingerprint=fingerprint).exclude(
        reporting_receipt__output__isnull=True,
    ).order_by("-id").values_list("id", "reporting_receipt").first()


def _indexed_cached_receipt(run, provider, source_id, key, fingerprint):
    """Use the fingerprint index, verifying the origin still retains this output."""
    from startup_updates.models import SourceExtractionReceipt
    from django.db.models.fields.json import KeyTransform
    retained = KeyTransform(key, KeyTransform("source_evidence", "run__result"))
    candidate = SourceExtractionReceipt.objects.filter(
        organization_id=run.organization_id, provider=provider, source_id=source_id,
        fingerprint=fingerprint, run__organization_id=run.organization_id, run__workflow=run.workflow,
    ).exclude(run_id=run.pk).exclude(run__status="cancelled").exclude(output__isnull=True).annotate(
        retained_receipt=retained, retained_output=KeyTransform("output", retained),
    ).filter(retained_receipt__fingerprint=fingerprint).exclude(
        retained_receipt__output__isnull=True,
    ).order_by("-run_id", "-id").values("run_id", "output", "retained_output").first()
    if candidate is not None and candidate["output"] == candidate["retained_output"]:
        return candidate
    return None


def _index_completed_receipt(run, provider, source_id, receipt):
    """Keep the newest run ID, even when older runs finish after newer ones."""
    from startup_updates.models import SourceExtractionReceipt
    from django.db import transaction
    if run.pk is None or run.organization_id is None:
        return
    identity = dict(organization_id=run.organization_id, provider=provider,
        source_id=source_id, fingerprint=receipt["fingerprint"])
    defaults = dict(output=receipt["output"], extraction_version=receipt["version"], run=run)
    with transaction.atomic():
        entry, created = SourceExtractionReceipt.objects.get_or_create(**identity, defaults=defaults)
        if not created:
            # Conditional UPDATE preserves the old newest-origin selection across
            # concurrent completions without copying a full ContentFactoryRun.
            SourceExtractionReceipt.objects.filter(pk=entry.pk, run_id__lte=run.pk).update(**defaults)


def stage_source(run, provider, source_id, bundle):
    """Pin a batch before dispatch; completed receipts can be replayed after retries."""
    receipt = source_receipt(run, provider, source_id, bundle)
    key = f"{provider}:{source_id}"
    if receipt_rows.enabled(run, provider):
        if not receipt_rows.stage(run, provider, source_id, receipt):
            return None
        # Only inspect the indexed legacy origin. A cache miss can be extracted
        # normally without scanning every pre-versioned run's checkpoint.
        indexed = _indexed_cached_receipt(run, provider, source_id, key, receipt["fingerprint"])
        cached = receipt_rows.cached_output(run, provider, source_id, receipt["fingerprint"],
            after_run=indexed["run_id"] if indexed else None)
        if cached is None and indexed:
            cached = indexed["output"]
        return {**bundle, "source_fingerprint": receipt["fingerprint"], "extraction_version": EXTRACTION_VERSION,
                "cached_extraction": cached}
    result = dict(run.result or {})
    evidence = dict(result.get("source_evidence") or {})
    previous = evidence.get(key) or {}
    if previous.get("fingerprint") == receipt["fingerprint"] and previous.get("output") is not None:
        return None
    evidence[key] = receipt
    result["source_evidence"] = evidence
    run.result = result
    # An indexed hit supplies an origin ID as a lower bound. Newer legacy runs
    # must still win (for example when an old run resumes after this migration).
    indexed = _indexed_cached_receipt(run, provider, source_id, key, receipt["fingerprint"])
    candidate = _legacy_cached_receipt(run, key, receipt["fingerprint"],
        after_id=indexed["run_id"] if indexed is not None else None)
    cached = (candidate[1].get("output") if candidate is not None
        else indexed["output"] if indexed is not None else None)
    return {**bundle, "source_fingerprint": receipt["fingerprint"], "extraction_version": EXTRACTION_VERSION, "cached_extraction": cached}


def complete_source(run, provider, source_id, output):
    key = f"{provider}:{source_id}"
    from rest_framework.exceptions import ValidationError
    row = None
    if receipt_rows.enabled(run, provider):
        row = receipt_rows.staged(run, provider, source_id)
        if row is None:
            raise ValidationError("No staged source receipt for this run. Read the extraction batch again.")
        receipt = row.output
    else:
        result = dict(run.result or {})
        evidence = dict(result.get("source_evidence") or {})
        receipt = evidence.get(key)
        if receipt is None:  # Legacy workers have no reusable receipt.
            return
    if output.get("source_fingerprint") != receipt["fingerprint"]:
        raise ValidationError("Source evidence changed; extract the current source revision.")
    if row is not None and row.extraction_version.startswith(receipt_rows.COMPLETE):
        if receipt.get("output") != json_value(output):
            raise ValidationError("A different extraction has already been saved for this source revision.")
        return
    receipt = copy.deepcopy(receipt)
    receipt["output"] = json_value(output)
    parsed = {item["id"]: item for item in receipt["output"].get("attachment_updates", [])}
    for attachment in receipt["bundle"].get("attachments", []):
        if attachment.get("id") in parsed:
            attachment.update(parsed[attachment["id"]])
    if row is not None:
        receipt_rows.complete(row, receipt)
        return
    evidence[key] = receipt
    result["source_evidence"] = evidence
    run.result = result
    _index_completed_receipt(run, provider, source_id, receipt)


def frozen_document_inputs(organization, run):
    """Read small headers first, then fetch each selected original once in UUID order."""
    from uuid import UUID
    from startup_updates.models import StartupManualDocument

    request = run.run_request or {}
    selected = request.get("manual_document_ids") or []
    identities = sorted({UUID(str(raw)) for raw in selected})
    def groups():
        for offset in range(0, len(identities), 128):
            yield StartupManualDocument.objects.filter(
                organization=organization, pk__in=identities[offset:offset + 128],
            ).order_by("pk")

    found = set()
    warnings = set()
    for group in groups():
        for pk, name, status, notes in group.select_for_update().values_list(
            "pk", "original_filename", "extraction_status", "parse_notes",
        ).iterator(128):
            found.add(str(pk))
            if status != "processed" or "OCR" in (notes or ""):
                warnings.add(f"{name}: {notes or 'text unavailable'}")

    def documents():
        for group in groups():
            for pk, name, text, status, uploaded, notes in group.values_list(
                "pk", "original_filename", "extracted_text", "extraction_status", "created_at", "parse_notes",
            ).iterator(1):
                payload = {"id": str(pk), "filename": name, "text": text, "status": status,
                           "uploaded_at": uploaded.isoformat(), "parse_notes": notes}
                yield {**payload, "content_hash": content_hash(payload)}

    header = {"summary": str(request.get("manual_summary") or ""), "documents": [],
              "missing_document_ids": sorted(set(map(str, selected)) - found)}
    return header, documents(), warnings


def frozen_manual_sources(organization, run):
    from django.db import transaction
    with transaction.atomic():
        header, documents, _ = frozen_document_inputs(organization, run)
        return {**header, "documents": list(documents)}


def refresh_manual_documents(organization, run):
    from startup_updates.models import StartupManualDocument
    from startup_updates.manual_documents import parse_manual_document
    from core.firebase_utils import download_storage_object_bytes
    warnings = []
    for document in StartupManualDocument.objects.filter(organization=organization, id__in=(run.run_request or {}).get("manual_document_ids", [])):
        if (document.metadata or {}).get("reporting_parser_version") == 2:
            continue
        try:
            raw = download_storage_object_bytes(document.storage_path)
            parsed = parse_manual_document(filename=document.original_filename, content_type=document.content_type, raw_bytes=raw)
            if parsed.extraction_status != "processed":
                warnings.append(f"{document.original_filename}: {parsed.parse_notes}")
                continue
            document.extracted_text = parsed.extracted_text
            document.extraction_status = parsed.extraction_status
            document.text_size_chars = len(parsed.extracted_text)
            document.parse_notes = parsed.parse_notes
            document.metadata = {**(document.metadata or {}), "reporting_parser_version": 2,
                "source_sha256": __import__("hashlib").sha256(raw).hexdigest()}
            document.save(update_fields=["extracted_text", "extraction_status", "text_size_chars", "parse_notes", "metadata", "updated_at"])
        except Exception as exc:
            warnings.append(f"{document.original_filename}: source re-extraction unavailable ({type(exc).__name__}).")
    return warnings
