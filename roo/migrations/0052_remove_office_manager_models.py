"""Drop the six tables of the retired Office Manager pilot.

Owner-approved table-removal migration. Before it runs in production an
operator must have run ``archive_office_manager_history`` (shipped in the
release before this one) and recorded the artefact's SHA-256 with the
approved migration plan. The archive is the only recovery path: reversing
this migration recreates empty tables, not the rows.

Each table is deleted before the tables it points at. Coworking bookings and
ledger rows are never touched; the ``office_manager`` booking source value is
kept and relabelled as retired history.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("roo", "0051_committee_portfolios"),
    ]

    operations = [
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
