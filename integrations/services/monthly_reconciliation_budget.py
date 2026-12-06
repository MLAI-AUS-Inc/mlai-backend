"""Admission bounds for optional accounting suggestions generated during Pulse."""
from contextlib import contextmanager
from datetime import timedelta

from django.db import connection, models, transaction
from django.db.models import F, Func, IntegerField, Max, Min, Q, Value
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Cast, Coalesce, Least, Length

from integrations import models as financial
from startup_updates import models as sources

MAX_ROWS = 64
MAX_BYTES = 64 * 1024


class MonthlyReconciliationLimit(Exception):
    def __init__(self, reason="full_input_budget"):
        super().__init__(reason)
        self.reason = reason


@contextmanager
def catalog_snapshot():
    # Preflight and all reads contributing to a proposal use the same catalog.
    # For callbacks, commit both classes of suggestions together.
    new_transaction = not connection.in_atomic_block
    with transaction.atomic():
        if new_transaction and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        yield


def candidates_exist(organization):
    payouts = financial.StripePayoutReconciliation
    return payouts.objects.filter(organization=organization, status__in=[
        payouts.STATUS_NEEDS_REVIEW, payouts.STATUS_READY, payouts.STATUS_FAILED,
    ]).exists() or financial.XeroStatementLineSnapshot.objects.filter(
        organization=organization, active=True,
    ).exclude(Q(ui_mode=financial.XeroStatementLineSnapshot.UI_GREEN_MATCH) |
              Q(ui_mode=financial.XeroStatementLineSnapshot.UI_UNKNOWN, ready_in_xero=True)).exists()


def request_fields(run):
    """A large founder source elsewhere in run_request is not accounting context."""
    from workflow_runs.models import ContentFactoryRun
    fields = ("startup_memory", "catalog_source_hashes", "dry_run")
    query = ContentFactoryRun.objects.filter(pk=run.pk).annotate(**{key: KeyTransform(key, "run_request") for key in fields})
    if any((size or 0) > MAX_BYTES for size in query.values_list(*(Length(Cast(F(key), models.TextField())) for key in fields)).get()):
        raise MonthlyReconciliationLimit
    return query.values(*fields).get()


def check_catalogs(organization):
    """Probe IDs and scalar sizes without transferring catalog or source bodies."""
    pending = financial.StripePayoutReconciliation
    payouts = pending.objects.filter(organization=organization, status__in=[pending.STATUS_NEEDS_REVIEW, pending.STATUS_READY, pending.STATUS_FAILED])
    queries = [(cls.objects.filter(organization=organization), None) for cls in (
        sources.LumaEventSelection, sources.LinearProjectArtifact, sources.LinearProjectSelection, sources.LinearProjectMemberArtifact,
        financial.HumanitixEvent, financial.ReconciliationMapping, financial.ReconciliationProfile,
    )]
    queries.extend([
        (financial.HumanitixEventFinancialSummary.objects.filter(event__organization=organization), None),
        (payouts, None),
        (financial.ReconciliationSuggestion.objects.filter(payout__in=payouts).exclude(status=financial.ReconciliationSuggestion.STATUS_SUPERSEDED), None),
    ])
    from integrations.services.slack_source_privacy import slack_source_queryset
    lines = financial.XeroStatementLineSnapshot.objects.filter(organization=organization)
    queries.extend([(cls.objects.filter(organization=organization), None) for cls in (
        financial.XeroStatementLineSnapshot, financial.XeroStatementScan, financial.XeroStatementPosting, financial.XeroStatementSuggestion,
        financial.ReconciliationDecision, financial.ReconciliationRule, financial.ReconciliationPartyIdentity,
    )])
    if lines.filter(active=True).exists():
        from integrations.services.xero_statement_reconciliation import STATEMENT_ENTITY_EVIDENCE_WINDOW_DAYS, STATEMENT_EVIDENCE_WINDOW_DAYS
        bounds = lines.filter(active=True).aggregate(first=Min("transaction_date"), last=Max("transaction_date"))
        days = max(STATEMENT_ENTITY_EVIDENCE_WINDOW_DAYS, STATEMENT_EVIDENCE_WINDOW_DAYS)
        start, end = bounds["first"]-timedelta(days=days), bounds["last"]+timedelta(days=days+1)
        queries.extend([
            (financial.ExternalFinancialRecord.objects.filter(organization=organization, record_type=financial.ExternalFinancialRecord.RECORD_XERO_BILL), None),
            (sources.GmailMessageArtifact.objects.filter(organization=organization, internal_date__date__gte=start, internal_date__date__lt=end),
                ["subject", "from_address", "snippet", "cleaned_text", "body_preview", "attachment_manifest"]),
            (slack_source_queryset(sources.SlackMessageArtifact).filter(organization=organization, posted_at__date__gte=start, posted_at__date__lt=end),
                ["channel_id", "channel_name", "slack_message_ts", "author_name", "text", "cleaned_text"]),
        ])
    rows_left, bytes_left = MAX_ROWS, MAX_BYTES
    for queryset, names in queries:
        ids = list(queryset.order_by().values_list("pk", flat=True)[:rows_left + 1])
        if len(ids) > rows_left:
            raise MonthlyReconciliationLimit
        if not ids:
            continue
        rows_left -= len(ids)
        selected = queryset.filter(pk__in=ids).order_by()
        fields = [f for f in queryset.model._meta.concrete_fields
                  if (not names or f.name in names) and isinstance(f, (models.TextField, models.CharField, models.JSONField))]
        sizes = Value(0)
        for field in fields:
            value = F(field.name)
            if isinstance(field, models.JSONField):
                if connection.vendor == "postgresql":
                    # Check the stored size before PostgreSQL expands a large
                    # JSON value into text for its exact byte count.
                    stored = Func(value, function="pg_column_size", output_field=IntegerField())
                    if selected.alias(storage_bytes=stored).filter(storage_bytes__gt=MAX_BYTES).exists():
                        raise MonthlyReconciliationLimit
                value = Cast(value, output_field=models.TextField())
            size = (Func(value, function="octet_length", output_field=IntegerField())
                    if connection.vendor == "postgresql" else Length(value) * 4)
            sizes = sizes + Least(Coalesce(size, Value(0)), Value(MAX_BYTES + 1))
        for size in selected.annotate(admission_bytes=sizes).values_list("admission_bytes", flat=True):
            bytes_left -= size
            if bytes_left < 0:
                raise MonthlyReconciliationLimit
