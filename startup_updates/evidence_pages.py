"""Bounded reads of a run's immutable monthly evidence snapshot."""

import base64
import json
from functools import partial
from itertools import islice
from types import SimpleNamespace

from django.core import signing
from django.db import connection, transaction
from django.db.models.fields.json import KeyTransform
from django.http import Http404
from rest_framework.fields import IntegerField
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import HasRooApiKey
from integrations.services.external_connectors import ConnectorOAuthError
from startup_updates.activity_scope import require_month_source_contract
from startup_updates.api_views import (
    _locked_pipeline_run_context,
    _reject_if_run_cancelled,
    _slack_authority_error_response,
)
from startup_updates.execution import validate_execution
from startup_updates.models import MonthlyEvidenceSnapshot
from startup_updates.monthly_snapshot_archive import FRAGMENT_BYTES, MARKER
from startup_updates.revisions import RevisionConflict
from startup_updates.work_units import projected_run_authority


# Bounded JSON on the wire even after base64 overhead and receipt metadata.
PAGE_BYTES = 24 * 1024
PAGE_ENTRIES = 16
CURSOR_SALT = "startup-updates.evidence-pages.v1"
_SECTIONS = {
    "events": ("payload -> 'events'", "array"),
    "metrics": ("payload -> 'metrics'", "array"),
    "source_evidence": ("payload -> 'source_evidence'", "object"),
    "manual_documents": ("payload #> '{manual_sources,documents}'", "array"),
    "metadata": (
        """jsonb_set(payload - ARRAY['events', 'metrics', 'source_evidence', 'source_evidence_archive'],
                     '{manual_sources}', COALESCE((payload -> 'manual_sources') - 'documents',
                                                 '{}'::jsonb), false)""",
        "object",
    ),
}


def _snapshot_scope(scope, snapshot_id, organization_id):
    """Load only the fields needed for authorization and snapshot identity."""
    row = get_object_or_404(
        MonthlyEvidenceSnapshot.objects.annotate(
            snapshot_period=KeyTransform("period", "payload"),
            archive=KeyTransform("source_evidence_archive", "payload"),
            narrative_period=KeyTransform("narrative_period", "payload"),
            source_period_contract=KeyTransform("source_period_contract", "payload"),
        ).values("id", "month", "content_hash", "snapshot_period", "narrative_period", "source_period_contract", "archive"),
        pk=snapshot_id,
        organization_id=organization_id,
    )
    require_month_source_contract(
        scope,
        snapshot=SimpleNamespace(
            month=row["month"],
            payload={
                "period": row["snapshot_period"],
                "narrative_period": row["narrative_period"],
                "source_period_contract": row["source_period_contract"],
            },
        ),
    )
    return row


def _position(token, identity):
    if token is None:
        return 0, 0
    if len(token) > 1024:
        raise ValidationError({"cursor": "Invalid evidence cursor."})
    try:
        scope, ordinal, offset = signing.loads(token, salt=CURSOR_SALT)
        if scope == identity and type(ordinal) is int and type(offset) is int and min(ordinal, offset) >= 0:
            return ordinal, offset
    except (signing.BadSignature, TypeError, ValueError):
        pass
    raise ValidationError({"cursor": "Invalid evidence cursor."})


def _postgres_entries(snapshot, organization_id, section, ordinal, offset):
    expression, node_type = _SECTIONS[section]
    if node_type == "array":
        empty = "'[]'::jsonb"
        members = """
            SELECT item_index::bigint AS ordinal, jsonb_build_array(item_index, section -> item_index) AS entry
            FROM snapshot,
            LATERAL generate_series(%s::integer,
                LEAST(%s::integer + %s, jsonb_array_length(section) - 1)) AS indices(item_index)
        """
        bounds = [ordinal, ordinal, PAGE_ENTRIES]
    else:
        empty = "'{}'::jsonb"
        members = """
            SELECT row_number() OVER (ORDER BY key COLLATE "C") - 1 + %s AS ordinal,
                   jsonb_build_array(key, value) AS entry
            FROM snapshot,
            LATERAL (
                SELECT key, value FROM jsonb_each(section)
                ORDER BY key COLLATE "C" OFFSET %s LIMIT %s
            ) AS entries
        """
        bounds = [ordinal, ordinal, PAGE_ENTRIES + 1]
    # The path expression and relation name are internal constants. All
    # operands from requests and run state are parameters.
    table = connection.ops.quote_name(MonthlyEvidenceSnapshot._meta.db_table)
    sql = f"""
        WITH snapshot AS (
            SELECT COALESCE({expression}, {empty}) AS section
            FROM {table} WHERE id = %s AND organization_id = %s
        ), members AS ({members}), encoded AS (
            SELECT ordinal, convert_to(entry::text, 'UTF8') AS body,
                   CASE WHEN ordinal = %s THEN %s ELSE 0 END AS byte_offset
            FROM members
        )
        SELECT ordinal, octet_length(body), substring(body FROM byte_offset + 1 FOR %s)
        FROM encoded ORDER BY ordinal
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, [snapshot["id"], organization_id, *bounds, ordinal, offset, PAGE_BYTES])
        return cursor.fetchall()


def _archived_entries(snapshot, organization_id, section, ordinal, offset):
    """Read one page of logical [key,value] JSON directly from frozen chunks."""
    from startup_updates.models import MonthlyEvidenceFragment

    marker = snapshot["archive"]
    from startup_updates.monthly_snapshot_archive import COUNT_FIELDS
    size_key = COUNT_FIELDS[section]
    if (not isinstance(marker, dict) or marker.get("version") != 1 or type(marker.get(size_key)) is not int
            or not 0 <= ordinal <= marker[size_key]):
        raise RevisionConflict("Invalid frozen evidence archive.")
    count = marker[size_key]
    records = MonthlyEvidenceFragment.objects.filter(snapshot_id=snapshot["id"], snapshot__organization_id=organization_id,
                                                      section=section)
    heads = list(records.filter(ordinal__gte=ordinal, offset=0).order_by("ordinal").values_list(
        "ordinal", "entry_key", "entry_bytes")[:PAGE_ENTRIES + 1])
    if len(heads) != min(PAGE_ENTRIES + 1, count - ordinal):
        raise RevisionConflict("Frozen evidence entries are missing.")
    page = []
    available = PAGE_BYTES
    for index, (position, key, length) in enumerate(heads):
        if position != ordinal + index:
            raise RevisionConflict("Frozen evidence ordinals are incomplete.")
        start = offset if index == 0 else 0
        if section == "manual_documents" and key != str(position):
            raise RevisionConflict("Frozen evidence document index changed.")
        wire_key = key if section == "source_evidence" else position
        prefix = b"[" + json.dumps(wire_key, ensure_ascii=False, allow_nan=False).encode("utf-8") + b","
        total = len(prefix) + length + 1
        if not 0 <= start < total:
            raise RevisionConflict("Invalid frozen evidence fragment offset.")
        if index == PAGE_ENTRIES or available == 0:
            page.append((position, total, b""))  # one lookahead row for the cursor
            break
        end = min(start + available, total)
        body = bytearray(prefix[start:end])
        begin_value = max(0, start - len(prefix))
        end_value = min(length, end - len(prefix))
        if end_value > begin_value:
            # Storage chunks begin on 24 KiB offsets. A page can touch two
            # neighbouring chunks because its JSON key precedes the value.
            floor = begin_value // FRAGMENT_BYTES * FRAGMENT_BYTES
            chunks = records.filter(ordinal=position, offset__gte=floor, offset__lt=end_value).order_by("offset")
            current = begin_value
            for chunk_offset, chunk in chunks.values_list("offset", "data"):
                if not chunk_offset <= current < chunk_offset + len(chunk):
                    raise RevisionConflict("Frozen evidence fragments are incomplete.")
                take = min(end_value - current, chunk_offset + len(chunk) - current)
                body.extend(chunk[current - chunk_offset:current - chunk_offset + take])
                current += take
            if current != end_value:
                raise RevisionConflict("Frozen evidence fragments are incomplete.")
        if end == total:
            body.extend(b"]")
        page.append((position, total, bytes(body)))
        available -= len(body)
        if end < total:
            break
    return page


def _sqlite_entries(snapshot, organization_id, section, ordinal, offset):
    # SQLite is a local fallback; PostgreSQL projects these parts in the database.
    payload = MonthlyEvidenceSnapshot.objects.values_list("payload", flat=True).get(
        pk=snapshot["id"], organization_id=organization_id,
    )
    if section == "metadata":
        value = {key: val for key, val in payload.items() if key not in {"events", "metrics", "source_evidence", MARKER}}
        if "manual_sources" in value:
            value["manual_sources"] = {
                key: val for key, val in value["manual_sources"].items() if key != "documents"
            }
    elif section == "manual_documents":
        value = (payload.get("manual_sources") or {}).get("documents") or []
    else:
        value = payload.get(section) or []
    members = sorted(value.items()) if isinstance(value, dict) else enumerate(value)
    rows = []
    for index, member in enumerate(islice(members, ordinal, ordinal + PAGE_ENTRIES + 1), ordinal):
        body = json.dumps(member, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        start = offset if index == ordinal else 0
        rows.append((index, len(body), body[start:start + PAGE_BYTES]))
    return rows


def _page(rows, identity, ordinal, offset):
    available = PAGE_BYTES
    items = []
    next_position = None
    for index, total_bytes, data in rows[:PAGE_ENTRIES]:
        start = offset if index == ordinal else 0
        fragment = bytes(data[:available])
        items.append({
            "ordinal": index,
            "offset": start,
            "length": total_bytes,
            "data": base64.b64encode(fragment).decode("ascii"),
        })
        available -= len(fragment)
        end = start + len(fragment)
        if end < total_bytes:
            next_position = (index, end)
            break
        if available == 0 or len(items) == PAGE_ENTRIES:
            if len(rows) > len(items):
                next_position = (index + 1, 0)
            break
    return items, signing.dumps([identity, *next_position], salt=CURSOR_SALT) if next_position else None


class StartupUpdateEvidencePagesView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def get(self, request, run_id):
        section = request.query_params.get("section")
        if section not in _SECTIONS:
            raise ValidationError({"section": "Choose a supported evidence section."})
        try:
            run, organization, _binding, _connection, _profile = _locked_pipeline_run_context(run_id, request=request, load=partial(projected_run_authority, monthly=True))
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        cancelled = _reject_if_run_cancelled(run)
        if cancelled is not None:
            return cancelled
        validate_execution(run, request.headers.get("X-Pulse-Execution-Token"), required=True)
        scope = run.run_request or {}
        require_month_source_contract(scope)
        month = scope.get("target_month") or scope.get("current_month")
        pin = (scope.get("evidence_snapshots") or {}).get(month) or {}
        if not pin.get("snapshot_id") or organization.pk != run.organization_id:
            raise Http404("The run does not have a frozen evidence snapshot.")
        snapshot = _snapshot_scope(scope, pin["snapshot_id"], organization.pk)
        identity = [run.run_id, snapshot["id"], snapshot["content_hash"], section]
        if "revision_id" in request.query_params or "revision_hash" in request.query_params:
            from startup_updates.models import MonthlyUpdateDraft
            revision_id = IntegerField(min_value=1, max_value=2**63 - 1).run_validation(
                request.query_params.get("revision_id"))
            revision_hash = request.query_params.get("revision_hash")
            saved = (scope.get("saved_revisions") or {}).get(month) or {}
            if saved.get("revision_id") != revision_id or not isinstance(revision_hash, str) or len(revision_hash) != 64:
                raise RevisionConflict("Review requires this run's committed revision.")
            current = MonthlyUpdateDraft.objects.select_for_update().filter(
                organization=organization, month=month, run=run, current_revision_id=revision_id,
                current_revision__content_hash=revision_hash, current_revision__snapshot_id=snapshot["id"],
                current_revision__validation__run_id=run.run_id,
            )
            if scope.get("update_id"):
                current = current.filter(pk=scope["update_id"])
            if current.only("id").first() is None:
                raise RevisionConflict("The saved revision changed during review.")
            identity.extend((revision_id, revision_hash))
        ordinal, offset = _position(request.query_params.get("cursor"), identity)
        read_entries = _postgres_entries if connection.vendor == "postgresql" else _sqlite_entries
        marker = snapshot.get("archive")
        if marker is not None and (section == "source_evidence" or
                                   (section == "manual_documents" and isinstance(marker, dict) and "documents" in marker) or
                                   (section == "events" and isinstance(marker, dict) and "events" in marker)):
            rows = _archived_entries(snapshot, organization.pk, section, ordinal, offset)
        else:
            rows = read_entries(snapshot, organization.pk, section, ordinal, offset)
        items, next_cursor = _page(rows, identity, ordinal, offset)
        return Response({
            "snapshotId": snapshot["id"],
            "snapshotHash": snapshot["content_hash"],
            "month": month,
            "section": section,
            "entries": items,
            "nextCursor": next_cursor,
        }, headers={"Cache-Control": "private, no-store"})


def paged_review_header(run, draft, revision):
    """Offer paged review only for the canonical monthly snapshot layout."""
    from startup_updates.financial_history import history_review_evidence
    from startup_updates.revisions import saved_revision_reference
    from startup_updates.api_views import _serialize_draft

    snapshot = revision.snapshot
    _snapshot_scope(run.run_request, snapshot.pk, run.organization_id)
    supported = MonthlyEvidenceSnapshot.objects.filter(
        pk=snapshot.pk, organization_id=run.organization_id,
        payload__has_keys=["metrics", "events", "source_evidence", "manual_sources"],
        payload__manual_sources__has_key="documents",
    ).exists()
    if not supported:
        return None
    # Preserve the originally pinned history, even if it comes from a prior
    # revision. Never use newer current-period numbers as historical proof.
    if isinstance((revision.structured_memo or {}).get("financial_history"), dict):
        proof = history_review_evidence(revision)
    else:
        proof = MonthlyEvidenceSnapshot.objects.filter(pk=snapshot.pk).values_list(
            "payload__financial_history_evidence", flat=True).get()
    return {
        **_serialize_draft(draft, include_revision=False),
        "structured_memo": revision.structured_memo, "rendered_markdown": revision.rendered_markdown,
        **saved_revision_reference(revision), "receiptVersion": 2, "evidencePagesVersion": 1,
        "reviewContext": {"financialHistoryEvidence": proof},
    }
