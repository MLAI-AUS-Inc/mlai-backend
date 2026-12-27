"""Read-only audit of Roo migration identities and paid coworking provenance.

The audit never writes. It checks four things before an operator runs
migrations or retires historical tables:

1. Colliding historical migration identities, which need an attestation.
2. Schema markers for quest progress, boost, microroo and meeting-room migrations.
3. That the append-only 0036-0039 chain on disk and in ``django_migrations``
   holds exactly the reviewed identities, in order. These names belong to the
   retired free-day pilot's history and are kept here only as identities.
4. That every future paid coworking booking records its purchased/earned
   split (``unreconciled_paid_bookings``). This check reads only
   ``roo_coworkingbooking`` and ``roo_ledger``, so it keeps running after the
   pilot's tables are removed. ``reconcile_coworking_provenance`` repairs
   what it reports.
"""

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection


REPORT_VERSION = 1
MELBOURNE = ZoneInfo("Australia/Melbourne")
MIGRATION_PREFIXES = (
    "0011",
    "0029",
    "0030",
    "0031",
    "0032",
    "0034",
    "0035",
    "0036",
    "0037",
    "0038",
    "0039",
)
CANONICAL_IDENTITIES = {
    "quest_progress": "0011_questprogress",
    "boost": "0029_boostpostadmission_and_more",
    "microroo": "0030_microroo_and_coding_billing",
    "meeting_room": "0031_meeting_room_booking",
}
# Historical, append-only identities. Each one must be recorded only after
# the one before it.
HISTORICAL_CHAIN = (
    "0034_officemanagerday_coworkingbooking_booking_source_and_more",
    "0035_protect_office_manager_assignment_day",
    "0036_office_manager_attempts_and_provenance",
    "0037_quarantine_legacy_office_manager_provenance",
    "0038_office_manager_claim_generation",
    "0039_supersede_reopened_office_manager_attempts",
)
# The reviewed source tree holds exactly these identities for each prefix.
REVIEWED_IDENTITIES_BY_PREFIX = {
    "0036": frozenset(
        {
            "0036_office_manager_attempts_and_provenance",
            "0036_sanitize_coworking_operation_receipts",
        }
    ),
    "0037": frozenset({"0037_quarantine_legacy_office_manager_provenance"}),
    "0038": frozenset({"0038_office_manager_claim_generation"}),
    "0039": frozenset({"0039_supersede_reopened_office_manager_attempts"}),
}
HISTORICAL_IDENTITIES = {
    "0029_officemanagerday_coworkingbooking_booking_source_and_more": (
        "0034_officemanagerday_coworkingbooking_booking_source_and_more"
    ),
    "0030_officemanagerday_coworkingbooking_booking_source_and_more": (
        "0034_officemanagerday_coworkingbooking_booking_source_and_more"
    ),
    "0031_protect_office_manager_assignment_day": (
        "0035_protect_office_manager_assignment_day"
    ),
    "0030_meeting_room_booking": "0031_meeting_room_booking",
    "0031_small_and_big_meeting_rooms": "0032_small_and_big_meeting_rooms",
}
REQUIRED_SCHEMA = {
    "quest_progress": {
        "roo_questprogress": {
            "id",
            "slack_user_id",
            "quest_id",
            "current_count",
            "completed",
            "first_progress_at",
            "completed_at",
            "created_at",
            "updated_at",
        },
    },
    "boost": {
        "roo_boostpostadmission": {"id", "submission_key"},
    },
    "microroo": {
        "roo_pointsaccount": {
            "balance_microroo",
            "earned_balance_microroo",
            "purchased_topup_balance_microroo",
            "microroo_initialized",
        },
        "roo_ledger": {"delta_microroo", "points_delta_microroo"},
        "roo_codingpricingversion": {"id", "version"},
        "roo_codingturn": {"id", "idempotency_key"},
        "roo_codingmodelcall": {"id", "call_id"},
    },
    "meeting_room": {
        "roo_meetingroom": {"id", "slug"},
        "roo_meetingroomblock": {"id", "room_id", "starts_at", "ends_at"},
        "roo_meetingroombooking": {
            "id",
            "room_id",
            "user_id",
            "purchased_points_cost",
        },
    },
}
PAID_PROVENANCE_TABLES = ("roo_coworkingbooking", "roo_ledger")
PAID_PROVENANCE_COLUMN = "purchased_points_cost_microroo"


def _uuid_text(value) -> str:
    """Return stable hyphenated UUID text across SQLite and PostgreSQL."""
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return str(value)


def _applied_migration_names() -> list[str]:
    table_names = set(connection.introspection.table_names())
    if "django_migrations" not in table_names:
        return []
    placeholders = " OR ".join(["name LIKE %s"] * len(MIGRATION_PREFIXES))
    params = [f"{prefix}%" for prefix in MIGRATION_PREFIXES]
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT name FROM django_migrations "
            f"WHERE app = %s AND ({placeholders}) ORDER BY name",
            ["roo", *params],
        )
        return [str(row[0]) for row in cursor.fetchall()]


def _disk_identities(prefix: str) -> list[str]:
    migration_dir = Path(settings.BASE_DIR) / "roo" / "migrations"
    return sorted(path.stem for path in migration_dir.glob(f"{prefix}_*.py"))


def _schema_snapshot() -> dict[str, list[str]]:
    table_names = set(connection.introspection.table_names())
    relevant_tables = {
        table_name
        for requirements in REQUIRED_SCHEMA.values()
        for table_name in requirements
    }
    snapshot = {}
    with connection.cursor() as cursor:
        for table_name in sorted(relevant_tables & table_names):
            snapshot[table_name] = sorted(
                str(column.name)
                for column in connection.introspection.get_table_description(
                    cursor,
                    table_name,
                )
            )
    return snapshot


def _schema_group_report(snapshot: dict[str, list[str]]) -> dict[str, dict]:
    report = {}
    for group, requirements in REQUIRED_SCHEMA.items():
        missing = {}
        present_artifact_count = 0
        present_required_column_count = 0
        for table_name, required_columns in requirements.items():
            actual_columns = set(snapshot.get(table_name, []))
            if actual_columns:
                present_artifact_count += 1
            present_required_column_count += len(required_columns & actual_columns)
            missing_columns = sorted(required_columns - actual_columns)
            if missing_columns:
                missing[table_name] = missing_columns
        report[group] = {
            "complete": not missing,
            "missing": missing,
            "present_artifact_count": present_artifact_count,
            "present_required_column_count": present_required_column_count,
            "required_artifact_count": len(requirements),
        }
    return report


def unreconciled_paid_bookings() -> dict:
    """Find future paid points bookings with no recorded purchased split.

    Reads only ``roo_coworkingbooking`` and ``roo_ledger``. When those tables
    exist but the provenance column does not, the check fails closed.
    """
    table_names = set(connection.introspection.table_names())
    if not set(PAID_PROVENANCE_TABLES).issubset(table_names):
        return {"checked": False, "column_present": False, "bookings": []}
    with connection.cursor() as cursor:
        booking_columns = {
            str(column.name)
            for column in connection.introspection.get_table_description(
                cursor, "roo_coworkingbooking"
            )
        }
        if PAID_PROVENANCE_COLUMN not in booking_columns:
            return {"checked": True, "column_present": False, "bookings": []}
        local_date = datetime.now(MELBOURNE).date()
        cursor.execute(
            """
            SELECT b.id, b.user_id, b.date, b.points_cost
            FROM roo_coworkingbooking b
            WHERE b.status = %s
              AND b.booking_source = %s
              AND b.points_cost > 0
              AND b.date >= %s
              AND b.purchased_points_cost_microroo IS NULL
            ORDER BY b.date, b.id
            """,
            ["booked", "points", local_date],
        )
        bookings = [
            {
                "booking_id": _uuid_text(booking_id),
                "user_id": str(user_id),
                "date": booking_date.isoformat(),
                "points_cost": int(points_cost),
            }
            for booking_id, user_id, booking_date, points_cost
            in cursor.fetchall()
        ]
    return {"checked": True, "column_present": True, "bookings": bookings}


def _build_report() -> dict:
    applied = _applied_migration_names()
    applied_set = set(applied)
    schema = _schema_snapshot()
    schema_groups = _schema_group_report(schema)
    paid = unreconciled_paid_bookings()
    disk_identities = {
        prefix: _disk_identities(prefix)
        for prefix in REVIEWED_IDENTITIES_BY_PREFIX
    }
    issues = []
    histories = []

    for historical, replacement in sorted(HISTORICAL_IDENTITIES.items()):
        historical_applied = historical in applied_set
        replacement_applied = replacement in applied_set
        compatibility = "not_applied"
        if historical_applied:
            if not replacement_applied:
                compatibility = "unsafe_replacement_not_recorded"
                issues.append(
                    f"historical migration {historical} is recorded but "
                    f"replacement {replacement} is not"
                )
            else:
                compatibility = "requires_attestation"
        histories.append(
            {
                "identity": historical,
                "recorded": historical_applied,
                "replacement": replacement,
                "replacement_recorded": replacement_applied,
                "compatibility": compatibility,
            }
        )

    for group, identity in CANONICAL_IDENTITIES.items():
        marker = schema_groups[group]
        if identity in applied_set and not marker["complete"]:
            issues.append(
                f"canonical migration {identity} is recorded but its required "
                "schema markers are incomplete"
            )
        if identity not in applied_set and marker["present_required_column_count"]:
            issues.append(
                f"schema artifacts for {group} exist without canonical migration "
                f"{identity}"
            )

    for prefix, reviewed in sorted(REVIEWED_IDENTITIES_BY_PREFIX.items()):
        on_disk = set(disk_identities[prefix])
        recorded = {name for name in applied if name.startswith(f"{prefix}_")}
        if on_disk != reviewed:
            issues.append(
                "the reviewed source tree must contain exactly the approved "
                f"append-only roo.{prefix} migration identities"
            )
        if not recorded.issubset(reviewed):
            issues.append(f"an unapproved roo.{prefix} migration identity is recorded")
        if not recorded.issubset(on_disk):
            issues.append(
                f"recorded roo.{prefix} identity does not exist in the reviewed "
                "source tree"
            )

    for previous, identity in zip(HISTORICAL_CHAIN, HISTORICAL_CHAIN[1:]):
        if identity in applied_set and previous not in applied_set:
            issues.append(f"{identity} is recorded without {previous}")

    if paid["checked"] and not paid["column_present"]:
        issues.append(
            "roo_coworkingbooking has no purchased_points_cost_microroo column, "
            "so paid coworking provenance cannot be checked"
        )
    if paid["bookings"]:
        issues.append(
            "active paid coworking bookings require reconciled point-bucket provenance"
        )

    historical_applied = sorted(
        name for name in HISTORICAL_IDENTITIES if name in applied_set
    )
    return {
        "report_version": REPORT_VERSION,
        "database_vendor": connection.vendor,
        "inspected_prefixes": list(MIGRATION_PREFIXES),
        "applied_identities": applied,
        "canonical_identities": CANONICAL_IDENTITIES,
        "historical_chain": list(HISTORICAL_CHAIN),
        "disk_identities": disk_identities,
        "historical_identities": histories,
        "historical_applied": historical_applied,
        "schema": schema,
        "schema_groups": schema_groups,
        "data_invariants": {
            "paid_provenance_checked": paid["checked"],
            "unreconciled_paid_bookings": paid["bookings"],
        },
        "issues": sorted(set(issues)),
    }


def _fingerprint(report: dict) -> str:
    encoded = json.dumps(
        report,
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _load_attestation(path: str, *, expected_fingerprint: str) -> dict:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CommandError(f"Cannot read Roo migration attestation: {exc}") from exc
    if not isinstance(payload, dict):
        raise CommandError("Roo migration attestation must be a JSON object.")
    if payload.get("version") != REPORT_VERSION:
        raise CommandError("Roo migration attestation version is not supported.")
    if payload.get("decision") != "reviewed-compatible":
        raise CommandError(
            "Roo migration attestation decision must be reviewed-compatible."
        )
    if payload.get("report_sha256") != expected_fingerprint:
        raise CommandError(
            "Roo migration attestation does not match the current database report."
        )
    reviewed_by = str(payload.get("reviewed_by") or "").strip()
    if not reviewed_by:
        raise CommandError("Roo migration attestation must name reviewed_by.")
    try:
        reviewed_at = datetime.fromisoformat(
            str(payload.get("reviewed_at") or "").replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise CommandError(
            "Roo migration attestation reviewed_at must be ISO-8601."
        ) from exc
    if reviewed_at.tzinfo is None:
        raise CommandError(
            "Roo migration attestation reviewed_at must include a timezone."
        )
    if reviewed_at.astimezone(timezone.utc) > datetime.now(timezone.utc) + timedelta(
        minutes=5
    ):
        raise CommandError("Roo migration attestation reviewed_at is in the future.")
    return {
        "decision": payload["decision"],
        "reviewed_at": reviewed_at.isoformat(),
        "reviewed_by": reviewed_by,
    }


class Command(BaseCommand):
    help = (
        "Read-only audit of Roo migration identities and paid coworking "
        "booking provenance."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--attestation-file",
            help=(
                "Read an operator-reviewed JSON attestation tied to this database "
                "report fingerprint. The command never creates or changes it."
            ),
        )

    def handle(self, *args, **options):
        report = _build_report()
        report_sha256 = _fingerprint(report)
        output = {
            **report,
            "report_sha256": report_sha256,
            "status": "safe",
        }

        if report["issues"]:
            output["status"] = "unsafe"
            self.stdout.write(json.dumps(output, sort_keys=True))
            raise CommandError(
                "Roo migration history or coworking provenance is unsafe; resolve "
                "the reported issues before migrations: "
                + "; ".join(report["issues"])
            )

        if report["historical_applied"]:
            attestation_path = str(options.get("attestation_file") or "").strip()
            if not attestation_path:
                output["status"] = "attestation_required"
                self.stdout.write(json.dumps(output, sort_keys=True))
                raise CommandError(
                    "Historical Roo migration identities require an audited "
                    f"attestation for report {report_sha256}."
                )
            output["attestation"] = _load_attestation(
                attestation_path,
                expected_fingerprint=report_sha256,
            )
            output["status"] = "attested"

        self.stdout.write(json.dumps(output, sort_keys=True))
