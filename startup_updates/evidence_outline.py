"""The frozen evidence of a month, as the list of a startup's updates shows it."""

from django.db import connection
from django.db.models import F, JSONField
from django.db.models.expressions import RawSQL

from startup_updates.generation_inputs import drop_raw_reports, projected_payload
from startup_updates.models import MonthlyEvidenceSnapshot
from startup_updates.monthly_snapshot_archive import MARKER, logical_documents

# Every mail, report and event that a draft was written from. A year of updates
# holds many megabytes of them and no reader of the list uses them, so they
# travel only with the update itself (``updates/<id>/``).
RAW_SOURCES = ["source_evidence", "events", "charts", "metric_history", MARKER]


def _document_ids():
    """The saved uploads by id only: their text can be a whole report."""
    if connection.vendor == "postgresql":
        sql = "jsonb_path_query_array(payload, '$.manual_sources.documents[*].id')"
    else:
        sql = ("(SELECT json_group_array(json_extract(document.value, '$.id')) "
               "FROM json_each(payload, '$.manual_sources.documents') AS document)")
    return RawSQL(sql, (), output_field=JSONField())


def attach_evidence_outlines(drafts):
    """Give each update its current evidence without the raw sources, in one read."""
    revisions = [draft.current_revision for draft in drafts if draft.current_revision]
    if not revisions:
        return
    rows = MonthlyEvidenceSnapshot.objects.filter(
        pk__in={revision.snapshot_id for revision in revisions},
    ).defer("payload").annotate(
        outline=projected_payload(RAW_SOURCES, documents=False),
        document_ids=_document_ids(),
        archive=F(f"payload__{MARKER}"),
    )
    snapshots = {row.pk: row for row in rows}
    for row in snapshots.values():
        row.payload = drop_raw_reports(row.outline)
    for revision in revisions:
        snapshot = snapshots[revision.snapshot_id]
        documents = snapshot.document_ids
        if (snapshot.archive or {}).get("documents") and not (revision.structured_memo or {}).get("manual_documents"):
            # Only an update that names no uploads of its own falls back to the evidence's.
            stored = MonthlyEvidenceSnapshot(pk=snapshot.pk, payload={MARKER: snapshot.archive})
            documents = [document.get("id") for document in logical_documents(stored)]
        if documents and isinstance(snapshot.payload.get("manual_sources"), dict):
            snapshot.payload["manual_sources"]["documents"] = [{"id": pk} for pk in documents]
        revision.snapshot = snapshot
