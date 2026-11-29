"""Drop the six tables of the retired Office Manager pilot.

Owner-approved table-removal migration. Before it runs in production an
operator must have run ``archive_office_manager_history`` (shipped in the
release before this one) and recorded the artefact's SHA-256 with the
approved migration plan. The archive is the only recovery path: reversing
this migration recreates empty tables, not the rows.

The first operation fails closed: while any of the six tables holds rows, the
migration stops unless ``OFFICE_MANAGER_ARCHIVE_SHA256`` (the archive's
64-character hex SHA-256) is set in the environment, so a deploy that never
ran the archive cannot drop the history.

Each table is deleted before the tables it points at. Coworking bookings and
ledger rows are never touched; the ``office_manager`` booking source value is
kept and relabelled as retired history.
"""

import os
import re

from django.db import migrations, models

PILOT_MODELS = (
    "OfficeManagerRefundReversalProvenance",
    "OfficeManagerProvenanceBucketRepair",
    "OfficeManagerProvenanceReconciliation",
    "OfficeManagerClaimAttempt",
    "OfficeManagerAssignment",
    "OfficeManagerDay",
)
ARCHIVE_ENV = "OFFICE_MANAGER_ARCHIVE_SHA256"
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def require_archive(apps, schema_editor):
    """Refuse to drop rows that were never archived."""
    alias = schema_editor.connection.alias
    held = [name for name in PILOT_MODELS if apps.get_model("roo", name).objects.using(alias).exists()]
    if not held:
        return
    if SHA256.fullmatch(os.environ.get(ARCHIVE_ENV, "").strip().lower()):
        return
    raise RuntimeError(
        f"roo.0052 would drop Office Manager rows ({', '.join(held)}). Run archive_office_manager_history "
        f"from the previous release, store the artefact, and set {ARCHIVE_ENV} to its SHA-256 first."
    )


class Migration(migrations.Migration):

    dependencies = [
        ("roo", "0051_committee_portfolios"),
    ]

    operations = [
        migrations.RunPython(require_archive, migrations.RunPython.noop),
        migrations.DeleteModel(name="OfficeManagerRefundReversalProvenance"),
        migrations.DeleteModel(name="OfficeManagerProvenanceBucketRepair"),
        migrations.DeleteModel(name="OfficeManagerProvenanceReconciliation"),
        migrations.DeleteModel(name="OfficeManagerClaimAttempt"),
        migrations.DeleteModel(name="OfficeManagerAssignment"),
        migrations.DeleteModel(name="OfficeManagerDay"),
        migrations.AlterField(
            model_name="coworkingbooking",
            name="booking_source",
            field=models.CharField(
                choices=[
                    ("points", "Roo Points"),
                    ("office_manager", "Office Manager (retired, historical)"),
                ],
                default="points",
                max_length=30,
            ),
        ),
    ]
