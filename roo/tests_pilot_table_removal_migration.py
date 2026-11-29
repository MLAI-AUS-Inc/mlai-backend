"""Prove migration 0052 drops the retired pilot's six tables and nothing else.

Coworking bookings (including historical free days), their ledger rows and
the shared scheduler heartbeat table must survive the drop unchanged.
"""

import datetime
import os
from unittest import mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


PILOT_TABLES = {
    "roo_officemanagerday",
    "roo_officemanagerassignment",
    "roo_officemanagerclaimattempt",
    "roo_officemanagerprovenancereconciliation",
    "roo_officemanagerprovenancebucketrepair",
    "roo_officemanagerrefundreversalprovenance",
}


class PilotTableRemovalMigrationTests(TransactionTestCase):
    migrate_from = ("roo", "0051_committee_portfolios")
    migrate_to = ("roo", "0052_remove_office_manager_models")

    def setUp(self):
        super().setUp()
        self.leaf_nodes = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def tearDown(self):
        MigrationExecutor(connection).migrate(self.leaf_nodes)
        super().tearDown()

    def test_0052_drops_pilot_tables_and_keeps_bookings_and_ledger(self):
        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_from])
        self.assertLessEqual(PILOT_TABLES, set(connection.introspection.table_names()))

        apps = executor.loader.project_state([self.migrate_from]).apps
        User = apps.get_model("core", "User")
        Ledger = apps.get_model("roo", "Ledger")
        Booking = apps.get_model("roo", "CoworkingBooking")
        Day = apps.get_model("roo", "OfficeManagerDay")
        Assignment = apps.get_model("roo", "OfficeManagerAssignment")

        user = User.objects.create(
            email="pilot-migration@example.com",
            slack_id="UPILOTMIGRATION",
        )
        refund = Ledger.objects.create(
            user=user,
            delta=8,
            kind="REFUND",
            source="COWORKING",
            reference_type="OFFICE_MANAGER_ASSIGNMENT",
            reference_id="historical",
        )
        free_day = Booking.objects.create(
            user=user,
            date=datetime.date(2026, 9, 3),
            points_cost=0,
            original_points_cost=8,
            booking_source="office_manager",
        )
        day = Day.objects.create(
            date=free_day.date,
            status="closed",
            slack_channel_id="CCOWORK",
            claim_cutoff_at=datetime.datetime(
                2026, 9, 2, 23, tzinfo=datetime.timezone.utc
            ),
        )
        Assignment.objects.create(
            day=day,
            user=user,
            booking=free_day,
            refund_ledger_entry=refund,
        )

        # Without the archive's SHA-256 the drop refuses to touch rows.
        with mock.patch.dict(os.environ, {"OFFICE_MANAGER_ARCHIVE_SHA256": ""}):
            with self.assertRaisesMessage(RuntimeError, "OFFICE_MANAGER_ARCHIVE_SHA256"):
                MigrationExecutor(connection).migrate([self.migrate_to])
        self.assertLessEqual(PILOT_TABLES, set(connection.introspection.table_names()))

        executor = MigrationExecutor(connection)
        with mock.patch.dict(os.environ, {"OFFICE_MANAGER_ARCHIVE_SHA256": "a" * 64}):
            executor.migrate([self.migrate_to])

        tables = set(connection.introspection.table_names())
        self.assertEqual(PILOT_TABLES & tables, set())
        self.assertIn("roo_scheduleddiscoveryheartbeat", tables)
        apps = executor.loader.project_state([self.migrate_to]).apps
        Ledger = apps.get_model("roo", "Ledger")
        Booking = apps.get_model("roo", "CoworkingBooking")
        kept = Booking.objects.get(pk=free_day.pk)
        self.assertEqual(kept.booking_source, "office_manager")
        self.assertEqual(kept.points_cost, 0)
        self.assertEqual(kept.status, "booked")
        self.assertEqual(
            Ledger.objects.filter(reference_type__startswith="OFFICE_MANAGER").count(),
            1,
        )
        self.assertEqual(
            dict(Booking._meta.get_field("booking_source").choices)["office_manager"],
            "Office Manager (retired, historical)",
        )
