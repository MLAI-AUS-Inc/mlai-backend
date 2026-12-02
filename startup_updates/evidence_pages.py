"""Bounded reads of a run's immutable monthly evidence snapshot."""

import base64
import json
from itertools import islice
from types import SimpleNamespace

from django.core import signing
from django.db import connection, transaction
from django.db.models.fields.json import KeyTransform
from django.http import Http404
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
        """jsonb_set(payload - ARRAY['events', 'metrics', 'source_evidence'],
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
            narrative_period=KeyTransform("narrative_period", "payload"),
            source_period_contract=KeyTransform("source_period_contract", "payload"),
        ).values("id", "month", "content_hash", "snapshot_period", "narrative_period", "source_period_contract"),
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


def _sqlite_entries(snapshot, organization_id, section, ordinal, offset):
    # SQLite is a local fallback; PostgreSQL projects these parts in the database.
    payload = MonthlyEvidenceSnapshot.objects.values_list("payload", flat=True).get(
        pk=snapshot["id"], organization_id=organization_id,
    )
    if section == "metadata":
        value = {key: val for key, val in payload.items() if key not in {"events", "metrics", "source_evidence"}}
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
            run, organization, _binding, _connection, _profile = _locked_pipeline_run_context(run_id, request=request)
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
        ordinal, offset = _position(request.query_params.get("cursor"), identity)
        read_entries = _postgres_entries if connection.vendor == "postgresql" else _sqlite_entries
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
