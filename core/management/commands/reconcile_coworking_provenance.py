"""Record an operator-audited purchased/earned split for one paid booking.

This is the repair tool for what ``audit_roo_migrations`` reports as
``unreconciled_paid_bookings``. It handles ordinary paid points bookings only.
It refuses bookings from the retired free-day pilot and any booking that the
pilot ever refunded, because those carry history this command does not repair.

Every booking made since the provenance column was added records its split at
creation, so only older future bookings should ever need this.

Remove this command, together with the historical evidence table it writes
to, when that table is retired.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import User
from roo.models import (
    CoworkingBooking,
    Ledger,
    OfficeManagerAssignment,
    OfficeManagerProvenanceReconciliation,
)
from roo.services import CoworkingService, PointsService


class Command(BaseCommand):
    help = (
        "Verify and record an operator-audited purchased/earned allocation for "
        "one paid points coworking booking. No value is inferred."
    )

    def add_arguments(self, parser):
        parser.add_argument("--booking-id", required=True)
        parser.add_argument(
            "--purchased-microroo",
            required=True,
            type=int,
            help="Exact purchased-point portion of the original debit.",
        )
        parser.add_argument("--reviewed-by", required=True)
        parser.add_argument("--commit", action="store_true")

    def handle(self, *args, **options):
        booking_id = str(options["booking_id"]).strip()
        purchased_microroo = int(options["purchased_microroo"])
        reviewed_by = str(options["reviewed_by"]).strip()
        if not reviewed_by:
            raise CommandError("--reviewed-by must name the accountable operator")

        try:
            booking_snapshot = CoworkingBooking.objects.values(
                "user_id", "date"
            ).get(pk=booking_id)
        except (ValueError, CoworkingBooking.DoesNotExist) as exc:
            raise CommandError("Booking not found") from exc

        with transaction.atomic():
            # Match live mutations: principal -> date namespace -> booking.
            # The date lock fences service writers; identity drift is
            # rejected after the booking row is acquired.
            try:
                User.objects.select_for_update().get(
                    pk=booking_snapshot["user_id"]
                )
            except User.DoesNotExist as exc:
                raise CommandError("Booking owner not found") from exc
            CoworkingService._lock_booking_date(booking_snapshot["date"])
            try:
                booking = CoworkingBooking.objects.select_for_update().get(
                    pk=booking_id
                )
            except CoworkingBooking.DoesNotExist as exc:
                raise CommandError("Booking not found") from exc
            if (
                booking.user_id != booking_snapshot["user_id"]
                or booking.date != booking_snapshot["date"]
            ):
                raise CommandError(
                    "Booking identity changed while acquiring locks; retry"
                )
            if booking.booking_source != "points":
                raise CommandError(
                    "Only paid points bookings can be reconciled; historical "
                    "free-day bookings are kept as they are"
                )
            if OfficeManagerAssignment.objects.filter(
                booking_id=booking.pk,
                points_refunded__gt=0,
            ).exists():
                raise CommandError(
                    "This booking was refunded by the retired free-day pilot; "
                    "its history is archived, not repaired here"
                )

            total_microroo = PointsService.roo_to_microroo(
                max(0, int(booking.points_cost or 0))
            )
            if total_microroo <= 0:
                raise CommandError("Booking has no paid debit to reconcile")
            if not 0 <= purchased_microroo <= total_microroo:
                raise CommandError(
                    "Purchased allocation must be between zero and the original debit"
                )
            if (
                booking.purchased_points_cost_microroo is not None
                and booking.purchased_points_cost_microroo != purchased_microroo
            ):
                raise CommandError(
                    "Booking already records a different purchased allocation"
                )
            ledger = (
                Ledger.objects.filter(pk=booking.ledger_entry_id).first()
                if booking.ledger_entry_id
                else None
            )
            if (
                ledger is None
                or ledger.user_id != booking.user_id
                or ledger.kind != "SPEND"
                or ledger.source != "COWORKING"
                or ledger.delta_microroo != -total_microroo
                or ledger.reference_type != "COWORKING_BOOKING"
                or not CoworkingService.booking_debit_reference_matches(
                    booking,
                    ledger.reference_id,
                )
            ):
                raise CommandError(
                    "The booking does not have a matching authoritative debit ledger"
                )

            existing_evidence = (
                OfficeManagerProvenanceReconciliation.objects.select_for_update()
                .filter(booking=booking)
                .first()
            )
            if existing_evidence is not None and (
                existing_evidence.purchased_microroo != purchased_microroo
                or existing_evidence.debit_ledger_id != ledger.pk
                or existing_evidence.assignment_refund_snapshot != []
            ):
                raise CommandError(
                    "Booking already has different immutable reconciliation evidence"
                )

            self.stdout.write(
                "Verified booking "
                f"{booking.pk}: total={total_microroo}, "
                f"purchased={purchased_microroo}, reviewed_by={reviewed_by}"
            )
            if not options["commit"]:
                transaction.set_rollback(True)
                self.stdout.write("Dry run only; re-run with --commit to persist")
                return

            booking.purchased_points_cost_microroo = purchased_microroo
            booking.save(update_fields=["purchased_points_cost_microroo"])
            if existing_evidence is None:
                OfficeManagerProvenanceReconciliation.objects.create(
                    booking=booking,
                    debit_ledger=ledger,
                    purchased_microroo=purchased_microroo,
                    reviewed_by=reviewed_by,
                    assignment_refund_snapshot=[],
                )
            self.stdout.write(self.style.SUCCESS("Provenance reconciled"))
