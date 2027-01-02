"""Read only the frozen data that the Pulse draft writer uses."""

from types import SimpleNamespace

from django.db import connection
from django.db.models import F, JSONField
from django.db.models.expressions import RawSQL
from django.shortcuts import get_object_or_404

from startup_updates.models import MonthlyEvidenceSnapshot


def projected_payload(drop, *, documents=True):
    """The frozen payload without these fields and without the raw report behind each metric."""
    if connection.vendor == "postgresql":
        # Preserve order, hashes, and the remaining provenance for every metric.
        source = "payload - %s::text[]" if documents else "(payload - %s::text[]) #- '{manual_sources,documents}'"
        return RawSQL(f"""
            SELECT CASE WHEN jsonb_typeof(projected->'metrics') = 'array' THEN
                jsonb_set(projected, '{{metrics}}', COALESCE((
                    SELECT jsonb_agg(
                        CASE WHEN jsonb_typeof(m->'metadata') = 'object'
                             THEN m #- '{{metadata,report_payload}}' ELSE m END ORDER BY ordinal
                    ) FROM jsonb_array_elements(projected->'metrics') WITH ORDINALITY AS metric(m, ordinal)
                ), '[]'::jsonb))
            ELSE projected END
            FROM (SELECT {source} AS projected OFFSET 0) AS generation
        """, (drop,), output_field=JSONField())
    paths = [f"$.{key}" for key in drop] + ([] if documents else ["$.manual_sources.documents"])
    return RawSQL(f"json_remove(payload, {', '.join(['%s'] * len(paths))})", tuple(paths), output_field=JSONField())


def drop_raw_reports(payload):
    """SQLite's half of ``projected_payload``: PostgreSQL has removed the raw reports already."""
    if connection.vendor != "postgresql":
        for metric in payload.get("metrics") or []:
            if isinstance(metric, dict) and isinstance(metric.get("metadata"), dict):
                metric["metadata"].pop("report_payload", None)
    return payload


def generation_inputs(organization, snapshot_id, *, page_documents=False):
    """Project the writer's input while keeping the full snapshot for factual review."""
    # Strip only raw reports the writer removes before prompting its model.
    expr = projected_payload(["source_evidence", "charts", "metric_history", "source_evidence_archive"])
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
    return SimpleNamespace(month=row["month"], payload=drop_raw_reports(payload))
