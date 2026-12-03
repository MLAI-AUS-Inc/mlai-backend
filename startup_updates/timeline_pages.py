"""Freeze the monthly candidate input once and read ordered pages under the run's fence."""

import base64
from datetime import date, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from django.db import connection, transaction
from django.db.models import F, Value, Window, CharField
from django.db.models.functions import Cast, Collate, JSONObject, RowNumber
from django.urls import Resolver404, resolve
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import HasRooApiKey
from integrations.services.external_connectors import ConnectorOAuthError
from startup_updates.activity_scope import run_activity_period
from startup_updates.execution import validate_execution
from startup_updates.models import SourceExtractionReceipt
from startup_updates.revisions import RevisionConflict
from startup_updates.work_units import projected_run_authority

PROVIDER = "pulse_timeline_v1"
PAGE_BYTES = 24 * 1024
EVENT_FIELDS = (
    "id",
    "canonical_key",
    "event_type",
    "title",
    "summary",
    "event_date",
    "month_bucket",
    "sentiment",
    "investor_importance",
    "quantitative_facts",
    "confidence",
    "status",
    "needs_review",
)
METRIC_FIELDS = (
    "id",
    "metric_key",
    "metric_name",
    "value_text",
    "value_number",
    "unit",
    "observed_at",
    "period_month",
    "confidence",
    "summary",
    "source_provider",
)


def supports_timeline_pages(run):
    # This backend has no observations receiver. Preserve the optional 404
    # behavior without constructing observations for every event and metric.
    if connection.vendor != "postgresql" or not (run.run_request or {}).get(
        "target_month"
    ):
        return False
    try:
        resolve(f"/api/v1/startups/{run.organization_id}/memory/observations")
    except Resolver404:
        return True
    return False


def _rows(run):
    return SourceExtractionReceipt.objects.filter(
        organization_id=run.organization_id, run=run, provider=PROVIDER
    )


def _projection(query, *, month, kind, fields, ordering):
    # Reproduce the model input order, including lexical source IDs for equal
    # scores. One UNION statement below observes one MVCC snapshot of both tables.
    data = {name: F(name) for name in fields}
    if kind == "metrics":
        data["value_number"] = Cast("value_number", output_field=CharField())
    return (
        query.order_by()
        .annotate(
            timeline_month=month,
            timeline_kind=Value(kind),
            timeline_ordinal=Window(
                RowNumber(),
                partition_by=[month],
                order_by=[
                    *[F(field).desc(nulls_last=True) for field in ordering],
                    Collate(Cast("id", CharField()), "C").asc(),
                ],
            ),
            timeline_record=JSONObject(**data),
        )
        .values_list(
            "timeline_month", "timeline_kind", "timeline_ordinal", "timeline_record"
        )
    )


def capture(run, organization):
    existing = _rows(run).filter(source_id=run.run_id, fingerprint="manifest").first()
    if existing:
        return existing.output
    req = run.run_request
    months = list(dict.fromkeys(req.get("draft_months") or [req["target_month"]]))
    period = run_activity_period(req)
    events = organization.startup_events.filter(month_bucket__in=months)
    metrics = organization.startup_metric_observations.filter(period_month__in=months)
    event_month = F("month_bucket")
    if period:
        zone = ZoneInfo(period["timezone"])
        start = parse_datetime(period["start"]).astimezone(zone).date()
        end = (
            (parse_datetime(period["end"]) - timedelta(microseconds=1))
            .astimezone(zone)
            .date()
        )
        events = events.filter(run=run, event_date__range=(start, end))
        event_month = Value(date.fromisoformat(req["target_month"]))
    projected = _projection(
        events,
        month=event_month,
        kind="events",
        fields=EVENT_FIELDS,
        ordering=["investor_importance", "confidence"],
    ).union(
        _projection(
            metrics,
            month=F("period_month"),
            kind="metrics",
            fields=METRIC_FIELDS,
            ordering=["confidence"],
        ),
        all=True,
    )
    sql, params = projected.query.sql_with_params()
    table = connection.ops.quote_name(SourceExtractionReceipt._meta.db_table)
    groups = {
        month: {kind: {"count": 0, "high_water": 0} for kind in ("events", "metrics")}
        for month in months
    }
    with connection.cursor() as cursor:
        # Keep corpus-sized JSON inside PostgreSQL. Each immutable receipt is
        # one row, and the receipt index supplies all subsequent keyset reads.
        cursor.execute(
            f"""
            WITH inserted AS (
              INSERT INTO {table}
                (organization_id, run_id, provider, source_id, fingerprint, output, extraction_version, created_at)
              SELECT %s, %s, %s, concat(%s, ':', bucket, ':', kind),
                     lpad((ordinal-1)::text, 20, '0'), record, 'timeline-v1', now()
                FROM ({sql}) frozen(bucket,kind,ordinal,record)
              RETURNING source_id, output->>'id' AS source_pk
            )
            SELECT source_id, count(*), max(source_pk::bigint) FROM inserted GROUP BY source_id
        """,
            [organization.pk, run.pk, PROVIDER, run.run_id, *params],
        )
        for source_id, count, high in cursor.fetchall():
            month, kind = source_id.rsplit(":", 2)[1:]
            groups[month][kind] = {"count": count, "high_water": high}
    manifest = {
        "version": 1,
        "months": groups,
        "narrative_period": period,
        "memory_observations": "endpoint_unavailable",
    }
    row = _rows(run).create(
        organization=organization,
        run=run,
        provider=PROVIDER,
        source_id=run.run_id,
        fingerprint="manifest",
        extraction_version="timeline-v1",
        output=manifest,
    )
    return row.output


def page(run, manifest, month, kind, ordinal, offset):
    scope = manifest["months"].get(month, {}).get(kind)
    if scope is None or not 0 <= ordinal <= scope["count"] or not 0 <= offset < 2**30:
        raise ValidationError("Invalid frozen timeline position.")
    parts = []
    if ordinal == scope["count"]:
        if offset:
            raise ValidationError("Invalid frozen timeline offset.")
        return {"parts": parts, "next": None}
    table = connection.ops.quote_name(SourceExtractionReceipt._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT fingerprint, octet_length(raw),
                   substring(raw from CASE WHEN fingerprint=%s THEN %s ELSE 1 END for %s)
              FROM (SELECT fingerprint, convert_to(output::text,'UTF8') AS raw
                      FROM {table}
                     WHERE organization_id=%s AND run_id=%s AND provider=%s AND source_id=%s AND fingerprint >= %s
                     ORDER BY fingerprint LIMIT 16) candidates
             ORDER BY fingerprint
        """,
            [
                f"{ordinal:020d}",
                offset + 1,
                PAGE_BYTES,
                run.organization_id,
                run.pk,
                PROVIDER,
                f"{run.run_id}:{month}:{kind}",
                f"{ordinal:020d}",
            ],
        )
        remaining = PAGE_BYTES
        for key, length, raw in cursor.fetchall():
            if (
                key != f"{ordinal:020d}"
                or offset >= length
                or ordinal >= scope["count"]
            ):
                raise RevisionConflict("Frozen timeline is incomplete.")
            data = bytes(raw)[:remaining]
            parts.append(
                {
                    "ordinal": ordinal,
                    "offset": offset,
                    "length": length,
                    "data": base64.b64encode(data).decode(),
                }
            )
            remaining -= len(data)
            offset += len(data)
            if offset == length:
                ordinal += 1
                offset = 0
            if not remaining:
                break
    if not parts:
        raise RevisionConflict("Frozen timeline is incomplete.")
    return {
        "parts": parts,
        "next": None if ordinal == scope["count"] else [ordinal, offset],
    }


class TimelinePagesView(APIView):
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def _serve(self, request, run_id, create):
        from startup_updates.api_views import (
            _locked_pipeline_run_context,
            _slack_authority_error_response,
        )

        try:
            run, organization, _, _, _ = _locked_pipeline_run_context(
                run_id,
                request=request,
                load=partial(projected_run_authority, monthly=True),
            )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        validate_execution(
            run, request.headers.get("X-Pulse-Execution-Token"), required=True
        )
        if not supports_timeline_pages(run):
            raise RevisionConflict(
                "This monthly update does not support frozen timeline pages."
            )
        if create:
            return Response(capture(run, organization))
        manifest = (
            _rows(run)
            .filter(source_id=run.run_id, fingerprint="manifest")
            .values_list("output", flat=True)
            .first()
        )
        if not manifest:
            raise RevisionConflict("Capture the timeline before reading pages.")
        try:
            ordinal = int(request.query_params.get("ordinal", 0))
            offset = int(request.query_params.get("offset", 0))
        except (TypeError, ValueError):
            raise ValidationError("Invalid frozen timeline position.")
        return Response(
            page(
                run,
                manifest,
                request.query_params.get("month"),
                request.query_params.get("kind"),
                ordinal,
                offset,
            )
        )

    def post(self, request, run_id):
        return self._serve(request, run_id, True)

    def get(self, request, run_id):
        return self._serve(request, run_id, False)
