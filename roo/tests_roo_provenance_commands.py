"""Operator commands for Roo migration identity and coworking provenance.

Covers ``audit_roo_migrations`` (including the paid-booking provenance check
that must keep running after the retired pilot's tables go),
``reconcile_coworking_provenance`` and the read-only
``archive_office_manager_history`` export.
"""

from datetime import date, datetime, timedelta
import hashlib
import io
import json
from pathlib import Path
import tempfile
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from core.models import User
from .models import (
    CoworkingBooking,
    Ledger,
    OfficeManagerAssignment,
    OfficeManagerClaimAttempt,
    OfficeManagerDay,
    OfficeManagerProvenanceReconciliation,
    PointsAccount,
    QuestProgress,
)
from .services import CoworkingService, PointsService


MELBOURNE = ZoneInfo("Australia/Melbourne")


def _audit():
    stdout = io.StringIO()
    error = None
    try:
        call_command("audit_roo_migrations", stdout=stdout)
    except CommandError as exc:
        error = exc
    return json.loads(stdout.getvalue().splitlines()[0]), error


class QuestSchemaAuditTests(SimpleTestCase):
    def audit(self, recorded, columns):
        from core.management.commands import audit_roo_migrations as command

        with (
            patch.object(command, "_applied_migration_names", return_value=recorded),
            patch.object(command, "_schema_snapshot", return_value=columns),
            patch.object(command, "unreconciled_paid_bookings", return_value={
                "checked": False, "column_present": False, "bookings": [],
            }),
        ):
            return _audit()

    def test_recorded_quest_migration_requires_physical_table_and_all_columns(self):
        for snapshot in ({}, {"roo_questprogress": ["id", "quest_id"]}):
            with self.subTest(snapshot=snapshot):
                report, error = self.audit(["0011_questprogress"], snapshot)
                self.assertIsNotNone(error)
                self.assertEqual(report["status"], "unsafe")
                self.assertIn("0011", report["inspected_prefixes"])
                missing = report["schema_groups"]["quest_progress"]["missing"]
                self.assertIn("current_count", missing["roo_questprogress"])

    def test_current_quest_columns_require_the_matching_migration_record(self):
        snapshot = {"roo_questprogress": [field.column for field in QuestProgress._meta.fields]}
        report, error = self.audit([], snapshot)
        self.assertIsNotNone(error)
        self.assertEqual(report["status"], "unsafe")
        report, error = self.audit(["0011_questprogress"], snapshot)
        self.assertIsNone(error)
        self.assertEqual(report["status"], "safe")
        self.assertTrue(report["schema_groups"]["quest_progress"]["complete"])


class ProvenanceFixtures:
    def member(self, slack_id, balance=20):
        user = User.objects.create_user(
            email=f"{slack_id.lower()}@example.com",
            slack_id=slack_id,
        )
        PointsService.award(
            user=user,
            delta=balance,
            source="MANUAL",
            description="Provenance setup",
            created_by_slack_id="UADMIN",
            idempotency_key=f"provenance_setup:{slack_id}",
        )
        return user

    def legacy_paid_booking(self, user, days_ahead=7):
        """A paid booking whose split was never recorded, as before 0036."""
        booking, _ = CoworkingService.book(
            user,
            date.today() + timedelta(days=days_ahead),
            created_by_slack_id=user.slack_id,
        )
        CoworkingBooking.objects.filter(pk=booking.pk).update(
            purchased_points_cost_microroo=None
        )
        booking.refresh_from_db()
        return booking


class AuditRooMigrationsTests(ProvenanceFixtures, TestCase):
    def test_migrated_database_is_safe(self):
        report, error = _audit()

        self.assertIsNone(error)
        self.assertEqual(report["status"], "safe")
        self.assertEqual(report["issues"], [])
        self.assertTrue(report["data_invariants"]["paid_provenance_checked"])

    def test_future_paid_booking_without_bucket_provenance_is_unsafe(self):
        booking = CoworkingBooking.objects.create(
            user=User.objects.create_user(
                email="unknown-booking-provenance@example.com",
                slack_id="UUNKNOWNBOOKINGPROVENANCE",
            ),
            date=datetime(2030, 9, 2, 9, tzinfo=MELBOURNE).date(),
            points_cost=8,
            booking_source="points",
            purchased_points_cost_microroo=None,
        )

        report, error = _audit()

        self.assertIsNotNone(error)
        self.assertEqual(report["status"], "unsafe")
        self.assertEqual(
            report["data_invariants"]["unreconciled_paid_bookings"][0][
                "booking_id"
            ],
            str(booking.id),
        )

    def test_past_and_free_bookings_are_not_reported(self):
        user = self.member("UAUDITPAST")
        CoworkingBooking.objects.create(
            user=user,
            date=date.today() - timedelta(days=2),
            points_cost=8,
            booking_source="points",
            purchased_points_cost_microroo=None,
        )
        CoworkingBooking.objects.create(
            user=user,
            date=date.today() + timedelta(days=2),
            points_cost=0,
            booking_source="points",
            purchased_points_cost_microroo=None,
        )

        report, error = _audit()

        self.assertIsNone(error)
        self.assertEqual(
            report["data_invariants"]["unreconciled_paid_bookings"], []
        )

    def test_unreviewed_migration_identity_on_disk_is_unsafe(self):
        from core.management.commands import audit_roo_migrations

        with patch.object(
            audit_roo_migrations,
            "_disk_identities",
            side_effect=lambda prefix: (
                ["0037_quarantine_legacy_office_manager_provenance", "0037_extra"]
                if prefix == "0037"
                else sorted(
                    audit_roo_migrations.REVIEWED_IDENTITIES_BY_PREFIX[prefix]
                )
            ),
        ):
            report, error = _audit()

        self.assertIsNotNone(error)
        self.assertIn(
            "the reviewed source tree must contain exactly the approved "
            "append-only roo.0037 migration identities",
            report["issues"],
        )


class ReconcileCoworkingProvenanceTests(ProvenanceFixtures, TestCase):
    def reconcile(self, booking, purchased, *extra):
        stdout = io.StringIO()
        call_command(
            "reconcile_coworking_provenance",
            f"--booking-id={booking.pk}",
            f"--purchased-microroo={purchased}",
            "--reviewed-by=ops-review",
            *extra,
            stdout=stdout,
        )
        return stdout.getvalue()

    def test_dry_run_changes_nothing(self):
        booking = self.legacy_paid_booking(self.member("URECDRY"))

        output = self.reconcile(booking, 2_000_000)

        self.assertIn("Dry run only", output)
        booking.refresh_from_db()
        self.assertIsNone(booking.purchased_points_cost_microroo)
        self.assertFalse(OfficeManagerProvenanceReconciliation.objects.exists())

    def test_commit_records_split_and_evidence_and_clears_audit(self):
        booking = self.legacy_paid_booking(self.member("URECCOMMIT"))
        self.assertIsNotNone(_audit()[1])
        balances_before = PointsAccount.objects.values().get(user=booking.user)
        ledger_count_before = Ledger.objects.count()

        output = self.reconcile(booking, 2_000_000, "--commit")
        # A matching re-run is idempotent.
        self.reconcile(booking, 2_000_000, "--commit")

        self.assertIn("Provenance reconciled", output)
        booking.refresh_from_db()
        self.assertEqual(booking.purchased_points_cost_microroo, 2_000_000)
        evidence = OfficeManagerProvenanceReconciliation.objects.get(booking=booking)
        self.assertEqual(evidence.purchased_microroo, 2_000_000)
        self.assertEqual(evidence.debit_ledger_id, booking.ledger_entry_id)
        self.assertEqual(evidence.reviewed_by, "ops-review")
        self.assertEqual(evidence.assignment_refund_snapshot, [])
        self.assertEqual(Ledger.objects.count(), ledger_count_before)
        self.assertEqual(
            PointsAccount.objects.values().get(user=booking.user), balances_before
        )
        report, error = _audit()
        self.assertIsNone(error)
        self.assertEqual(report["status"], "safe")

    def test_refuses_unsafe_inputs(self):
        booking = self.legacy_paid_booking(self.member("URECREFUSE"))
        free_day = CoworkingBooking.objects.create(
            user=booking.user,
            date=booking.date + timedelta(days=1),
            points_cost=0,
            original_points_cost=8,
            booking_source="office_manager",
        )
        cases = (
            (free_day, 0, "Only paid points bookings"),
            (
                booking,
                PointsService.roo_to_microroo(booking.points_cost) + 1,
                "between zero and the original debit",
            ),
        )
        for target, purchased, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesMessage(CommandError, message):
                    self.reconcile(target, purchased, "--commit")

        self.reconcile(booking, 1_000_000, "--commit")
        with self.assertRaisesMessage(
            CommandError, "already records a different purchased allocation"
        ):
            self.reconcile(booking, 3_000_000, "--commit")

    def test_refuses_booking_without_matching_debit_ledger(self):
        booking = self.legacy_paid_booking(self.member("URECLEDGER"))
        CoworkingBooking.objects.filter(pk=booking.pk).update(ledger_entry=None)

        with self.assertRaisesMessage(
            CommandError, "matching authoritative debit ledger"
        ):
            self.reconcile(booking, 0, "--commit")

    def test_refuses_booking_the_pilot_refunded(self):
        booking = self.legacy_paid_booking(self.member("URECPILOT"))
        day = OfficeManagerDay.objects.create(
            date=booking.date,
            status="closed",
            slack_channel_id="CCOWORK",
            claim_cutoff_at=timezone.now(),
        )
        OfficeManagerAssignment.objects.create(
            day=day,
            user=booking.user,
            booking=booking,
            status="relinquished",
            points_refunded=8,
        )

        with self.assertRaisesMessage(CommandError, "refunded by the retired"):
            self.reconcile(booking, 0, "--commit")


class ArchiveOfficeManagerHistoryTests(ProvenanceFixtures, TestCase):
    def test_writes_all_six_tables_and_prints_matching_sha256(self):
        user = self.member("UARCHIVE")
        free_day = CoworkingBooking.objects.create(
            user=user,
            date=date(2026, 9, 3),
            points_cost=0,
            booking_source="office_manager",
        )
        day = OfficeManagerDay.objects.create(
            date=free_day.date,
            status="claimed",
            slack_channel_id="CCOWORK",
            claim_cutoff_at=timezone.now(),
        )
        assignment = OfficeManagerAssignment.objects.create(
            day=day, user=user, booking=free_day
        )
        OfficeManagerClaimAttempt.objects.create(
            attempt_id="6f1c3b52-7d3e-4c1f-9a51-0d6f3f4b2a10",
            slack_user_id=user.slack_id,
            booking_date=free_day.date,
            outcome="claimed",
            assignment=assignment,
        )
        paid = self.legacy_paid_booking(user)
        OfficeManagerProvenanceReconciliation.objects.create(
            booking=paid,
            debit_ledger=paid.ledger_entry,
            purchased_microroo=0,
            reviewed_by="ops-review",
        )
        counts_before = {
            model: model.objects.count()
            for model in (
                OfficeManagerDay, OfficeManagerAssignment,
                OfficeManagerClaimAttempt, OfficeManagerProvenanceReconciliation,
                CoworkingBooking, Ledger,
            )
        }

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "archive.json"
            stdout = io.StringIO()
            call_command(
                "archive_office_manager_history",
                f"--output={output}",
                stdout=stdout,
            )
            payload = output.read_bytes()

            with self.assertRaisesMessage(CommandError, "already exists"):
                call_command(
                    "archive_office_manager_history",
                    f"--output={output}",
                    stdout=io.StringIO(),
                )
            self.assertEqual(output.read_bytes(), payload)

        digest = hashlib.sha256(payload).hexdigest()
        self.assertIn(f"sha256 {digest}", stdout.getvalue())
        archive = json.loads(payload)
        tables = archive["tables"]
        self.assertEqual(
            set(tables),
            {
                "roo_officemanagerday",
                "roo_officemanagerassignment",
                "roo_officemanagerclaimattempt",
                "roo_officemanagerprovenancereconciliation",
                "roo_officemanagerprovenancebucketrepair",
                "roo_officemanagerrefundreversalprovenance",
            },
        )
        self.assertEqual(tables["roo_officemanagerday"]["row_count"], 1)
        self.assertEqual(
            tables["roo_officemanagerassignment"]["rows"][0]["booking_id"],
            str(free_day.pk),
        )
        self.assertEqual(tables["roo_officemanagerclaimattempt"]["row_count"], 1)
        self.assertEqual(
            tables["roo_officemanagerprovenancereconciliation"]["rows"][0][
                "booking_id"
            ],
            str(paid.pk),
        )
        self.assertEqual(
            tables["roo_officemanagerprovenancebucketrepair"]["row_count"], 0
        )
        self.assertEqual(
            {model: model.objects.count() for model in counts_before},
            counts_before,
        )
