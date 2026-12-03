"""Read only the frozen data that the Pulse draft writer uses."""

from types import SimpleNamespace

from django.db import connection
from django.db.models import F, JSONField
from django.db.models.expressions import RawSQL
from django.shortcuts import get_object_or_404

from startup_updates.models import MonthlyEvidenceSnapshot


def generation_inputs(organization, snapshot_id, *, page_documents=False):
    """Project the writer's input while keeping the full snapshot for factual review."""
    drop = ["source_evidence", "charts", "metric_history", "source_evidence_archive"]
    if connection.vendor == "postgresql":
        # Preserve order, hashes, and the remaining provenance for every metric.
        # Strip only raw reports the writer removes before prompting its model.
        expr = RawSQL("""
            SELECT CASE WHEN jsonb_typeof(projected->'metrics') = 'array' THEN
                jsonb_set(projected, '{metrics}', COALESCE((
                    SELECT jsonb_agg(
                        CASE WHEN jsonb_typeof(m->'metadata') = 'object'
                             THEN m #- '{metadata,report_payload}' ELSE m END ORDER BY ordinal
                    ) FROM jsonb_array_elements(projected->'metrics') WITH ORDINALITY AS metric(m, ordinal)
                ), '[]'::jsonb))
            ELSE projected END
            FROM (SELECT payload - %s::text[] AS projected OFFSET 0) AS generation
        """, (drop,), output_field=JSONField())
    else:
        expr = RawSQL("json_remove(payload, %s, %s, %s, %s)", tuple(f"$.{key}" for key in drop), output_field=JSONField())
    row = get_object_or_404(
        MonthlyEvidenceSnapshot.objects.annotate(writer_input=expr, archive=F("payload__source_evidence_archive")).values("month", "writer_input", "archive"),
        organization=organization, pk=snapshot_id,
    )
    payload = row["writer_input"]
    marker = row["archive"] or {}
    snapshot = MonthlyEvidenceSnapshot(pk=snapshot_id, payload={"source_evidence_archive": marker})
    if "events" in marker:
        if page_documents and marker["events"]:
            payload["paged_event_count"] = marker["events"]
        elif marker["events"]:
            from startup_updates.monthly_snapshot_archive import logical_events
            payload["events"] = list(logical_events(snapshot))
    if "documents" in marker:
        if page_documents:
            payload["manual_sources"]["paged_document_count"] = marker["documents"]
        elif marker["documents"]:
            from startup_updates.monthly_snapshot_archive import logical_documents
            payload["manual_sources"]["documents"] = list(logical_documents(snapshot))
    if connection.vendor != "postgresql":
        for metric in payload.get("metrics") or []:
            if isinstance(metric, dict) and isinstance(metric.get("metadata"), dict):
                metric["metadata"].pop("report_payload", None)
    return SimpleNamespace(month=row["month"], payload=payload)
