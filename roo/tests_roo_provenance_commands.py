"""Tests for ``audit_roo_migrations``.

The paid-booking provenance check (``unreconciled_paid_bookings``) must keep
running after the retired pilot's tables are removed, so it reads only
bookings and the ledger.
"""

from datetime import date, datetime, timedelta
import io
import json
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from core.models import User
from .models import CoworkingBooking
from .services import PointsService


MELBOURNE = ZoneInfo("Australia/Melbourne")


def _audit():
    stdout = io.StringIO()
    error = None
    try:
        call_command("audit_roo_migrations", stdout=stdout)
    except CommandError as exc:
        error = exc
    return json.loads(stdout.getvalue().splitlines()[0]), error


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
