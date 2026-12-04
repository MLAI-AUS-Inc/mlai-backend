"""Write the retired Office Manager pilot's six tables to one JSON artefact.

Read-only. Run it in production before the migration that drops these tables,
store the file in durable private storage, and record the printed SHA-256 with
that migration's approval. The artefact then replaces the tables as the record
of the pilot's history.

The reconciliation table also holds operator evidence for ordinary paid
bookings. Those rows are archived too; each one names its booking by id.

The artefact contains member ids and Slack identifiers, so keep it private.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.utils import timezone

from roo.models import (
    OfficeManagerAssignment,
    OfficeManagerClaimAttempt,
    OfficeManagerDay,
    OfficeManagerProvenanceBucketRepair,
    OfficeManagerProvenanceReconciliation,
    OfficeManagerRefundReversalProvenance,
)


ARCHIVE_VERSION = 1
# Parents first, so a reader can resolve each row's references in order.
ARCHIVED_MODELS = (
    OfficeManagerDay,
    OfficeManagerAssignment,
    OfficeManagerClaimAttempt,
    OfficeManagerProvenanceReconciliation,
    OfficeManagerProvenanceBucketRepair,
    OfficeManagerRefundReversalProvenance,
)


def _rows(model) -> list[dict]:
    fields = model._meta.concrete_fields
    return [
        {field.attname: field.value_from_object(row) for field in fields}
        for row in model.objects.order_by("pk").iterator()
    ]


def build_archive() -> dict:
    """Read all six tables from one consistent snapshot."""
    # Only an outermost transaction can still choose its isolation level.
    outermost = not connection.in_atomic_block
    with transaction.atomic():
        if connection.vendor == "postgresql" and outermost:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
        tables = {}
        for model in ARCHIVED_MODELS:
            rows = _rows(model)
            tables[model._meta.db_table] = {
                "model": model._meta.label,
                "row_count": len(rows),
                "rows": rows,
            }
    return {
        "archive_version": ARCHIVE_VERSION,
        "database_vendor": connection.vendor,
        "generated_at": timezone.now(),
        "tables": tables,
    }


def encode_archive(archive: dict) -> bytes:
    return json.dumps(
        archive,
        cls=DjangoJSONEncoder,
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        indent=1,
    ).encode("utf-8") + b"\n"


class Command(BaseCommand):
    help = (
        "Read-only: write the retired Office Manager tables to a JSON artefact "
        "and print its SHA-256."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--output",
            required=True,
            help="Path for the new JSON file. An existing file is never replaced.",
        )

    def handle(self, *args, **options):
        output = Path(str(options["output"]).strip())
        if not str(output):
            raise CommandError("--output must name a file")
        if output.exists():
            raise CommandError(f"{output} already exists; choose a new path")
        archive = build_archive()
        payload = encode_archive(archive)
        try:
            with output.open("xb") as handle:
                handle.write(payload)
        except OSError as exc:
            raise CommandError(f"Cannot write {output}: {exc}") from exc
        digest = hashlib.sha256(payload).hexdigest()
        for table, data in archive["tables"].items():
            self.stdout.write(f"{table}: {data['row_count']} rows")
        self.stdout.write(f"Wrote {output} ({len(payload)} bytes)")
        self.stdout.write(f"sha256 {digest}")
