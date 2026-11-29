"""The CRM check-in bridge, the first-event reward gate and ``verified_checkins``."""

from datetime import datetime, timedelta, timezone as dt_timezone
from uuid import uuid4
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, OperationalError, connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from community_chat.models import CommunityChatDevice
from community_chat.volunteer.badges import checkins
from community_chat.volunteer.badges.checkins import (
    BRIDGE_RULE_ID,
    THROTTLE_KEY,
    checkin_counts,
    match_registrations,
    run_crm_checkin_bridge,
    verified_checkins,
    verified_users_by_email,
)
from community_chat.volunteer.models import BadgeRuleState, VolunteerAttendance, VolunteerSourceReceipt
from community_chat.volunteer.receipts import record_luma_guest
from core.models import UserEmailAlias
from crm.models import Contact, CrmEvent, EventRegistration
from roo.models import Ledger

COMMUNITY = "badge-bridge-tests"
FLAGS = dict(
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_FROM="2026-06-01",
    COMMUNITY_CHAT_VOLUNTEER_ATTEND_REWARD_ACTIVE_FROM="",
    COMMUNITY_CHAT_VOLUNTEER_AWARDS_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_BONUSES_ENABLED=False,
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY,
    COMMUNITY_CHAT_VOLUNTEER_CHANNELS={"general": "general"},
)


@override_settings(**FLAGS)
class CheckinBridgeTests(TestCase):
    def setUp(self):
        cache.delete(THROTTLE_KEY)
        self.addCleanup(cache.delete, THROTTLE_KEY)
        self.event = CrmEvent.objects.create(luma_event_id="evt-live", name="Synthetic meetup")
        self.old_event = CrmEvent.objects.create(luma_event_id="evt-old", name="Synthetic past meetup")
        self.recent = timezone.now() - timedelta(hours=2)
        self.history = datetime(2026, 3, 1, 10, tzinfo=dt_timezone.utc)
        self.member = self.user("member", "a")

    def user(self, name, key=None, *, verified=True, device=True):
        user = get_user_model().objects.create_user(
            email=f"{name}@example.test", first_name=name,
            email_verified_at=timezone.now() if verified else None,
        )
        if device:
            enrolled = timezone.now() - timedelta(minutes=5)
            CommunityChatDevice.objects.create(user=user, public_key=uuid4().hex * 2, status="verified", verified_at=enrolled)
        return user

    def registration(self, email, *, event=None, at=None, user=None, guest="", removed=False):
        contact, _ = Contact.objects.get_or_create(email=email, defaults=dict(source="luma", user=user))
        return EventRegistration.objects.create(
            event=event or self.event, contact=contact, luma_guest_id=guest,
            checked_in_at=at or self.recent, removed_at=timezone.now() if removed else None,
        )

    def run_bridge(self):
        cache.delete(THROTTLE_KEY)
        return run_crm_checkin_bridge()

    def test_verified_primary_email_is_bridged_once(self):
        self.registration("member@example.test", guest="gst-1")
        result = self.run_bridge()
        self.assertEqual(result, {"status": "completed", "bridged": 1, "skipped": {}, "row_errors": {}})
        attendance = VolunteerAttendance.objects.get(user=self.member)
        self.assertEqual((attendance.event_id, attendance.community), ("evt-live", COMMUNITY))
        receipt = VolunteerSourceReceipt.objects.get(origin="luma", actor=self.member)
        self.assertEqual(receipt.source_key, "luma:evt-live:gst-1")
        # A re-run is a no-op: the cursor is past the row.
        self.assertEqual(self.run_bridge()["bridged"], 0)
        self.assertEqual(VolunteerSourceReceipt.objects.filter(origin="luma").count(), 1)

    def test_unverified_and_unmatched_rows_are_counted_and_skipped(self):
        unverified = self.user("unverified", "b", verified=False)
        no_device = self.user("nodevice", "c", device=False)
        aliased = self.user("aliased", "d")
        UserEmailAlias.objects.create(user=aliased, email="verified-alias@example.test", verified_at=timezone.now())
        alias_owner = self.user("aliasowner", "e")
        UserEmailAlias.objects.create(user=alias_owner, email="loose-alias@example.test")
        linked = self.user("linked", "f", verified=False)
        self.registration("unverified@example.test")
        self.registration("nodevice@example.test")
        self.registration("verified-alias@example.test")
        self.registration("loose-alias@example.test")
        self.registration("stranger@example.test")
        self.registration("crm-only@example.test", user=linked)
        self.registration("member@example.test", removed=True)
        result = self.run_bridge()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["bridged"], 1)
        self.assertEqual(result["skipped"], {"no_account": 1, "no_chat_device": 1, "unverified_email": 3})
        self.assertEqual(list(VolunteerAttendance.objects.values_list("user_id", flat=True)), [aliased.pk])
        for user in (unverified, no_device, alias_owner, linked, self.member):
            self.assertFalse(VolunteerAttendance.objects.filter(user=user).exists())

    def test_unverified_alias_never_matches(self):
        owner = self.user("owner", "g")
        UserEmailAlias.objects.create(user=owner, email="other-name@example.test")
        self.assertEqual(verified_users_by_email(["other-name@example.test"]), {})
        UserEmailAlias.objects.filter(user=owner).update(verified_at=timezone.now())
        self.assertEqual(verified_users_by_email(["Other-Name@example.test"]), {"other-name@example.test": owner.pk})

    def test_a_checkin_is_revisited_after_the_members_account_becomes_verified(self):
        member = self.user("late-member", verified=False)
        self.registration(member.email, guest="late-guest", user=member)
        self.assertEqual(self.run_bridge()["skipped"], {"unverified_email": 1})
        self.assertFalse(VolunteerAttendance.objects.filter(user=member).exists())
        get_user_model().objects.filter(pk=member.pk).update(email_verified_at=timezone.now())
        self.assertEqual(self.run_bridge()["bridged"], 1)
        self.assertEqual(self.run_bridge()["bridged"], 0)
        self.assertEqual(VolunteerAttendance.objects.filter(user=member).count(), 1)

    def test_crm_withdrawal_invalidates_badge_evidence_from_the_bridge(self):
        registration = self.registration(self.member.email, guest="removed-later")
        self.assertEqual(self.run_bridge()["bridged"], 1)
        self.assertEqual(checkins.checkin_counts([self.member.pk]), {self.member.pk: 1})
        EventRegistration.objects.filter(pk=registration.pk).update(removed_at=timezone.now())
        self.assertEqual(checkins.checkin_counts([self.member.pk]), {})
        self.assertTrue(VolunteerAttendance.objects.filter(user=self.member).exists())

    def test_dedupes_against_manual_receipt_with_the_same_key(self):
        registration = self.registration("member@example.test", guest="gst-2")
        record_luma_guest(user=self.member, event_id="evt-live",
                          guest={"id": "gst-2", "checked_in_at": registration.checked_in_at.isoformat()})
        result = self.run_bridge()
        self.assertEqual(result["bridged"], 1)
        self.assertEqual(VolunteerSourceReceipt.objects.filter(origin="luma").count(), 1)
        self.assertEqual(VolunteerAttendance.objects.filter(user=self.member).count(), 1)

    def test_manual_receipt_with_a_different_time_is_counted_not_raised(self):
        self.registration("member@example.test", guest="gst-3")
        record_luma_guest(user=self.member, event_id="evt-live",
                          guest={"id": "gst-3", "checked_in_at": (self.recent - timedelta(minutes=5)).isoformat()})
        result = self.run_bridge()
        self.assertEqual(result["skipped"], {"source_conflict": 1})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(BadgeRuleState.objects.get(rule_id=BRIDGE_RULE_ID).cursor_pk,
                         str(EventRegistration.objects.get().pk))

    def test_auto_sync_from_boundary_keeps_history_read_only(self):
        self.registration("member@example.test", event=self.old_event, at=self.history, guest="old")
        self.assertEqual(self.run_bridge()["bridged"], 0)
        self.assertFalse(VolunteerAttendance.objects.exists())
        self.assertFalse(VolunteerSourceReceipt.objects.filter(origin="luma").exists())
        [item] = verified_checkins([self.member.pk])
        self.assertEqual((item.event_id, item.source), ("evt-old", "crm"))
        self.assertFalse(Ledger.objects.filter(user=self.member).exists())

    @override_settings(COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_FROM="")
    def test_missing_auto_sync_from_keeps_the_bridge_off(self):
        self.registration("member@example.test")
        self.assertEqual(self.run_bridge(), {"status": "disabled", "reason": "auto_sync_from_unset"})
        self.assertFalse(VolunteerAttendance.objects.exists())

    def test_flags_off_and_throttle(self):
        for name in ("COMMUNITY_CHAT_VOLUNTEER_ENABLED", "COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_ENABLED",
                     "COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_ENABLED"):
            with self.subTest(name=name), override_settings(**{name: False}):
                self.assertEqual(self.run_bridge()["status"], "disabled")
        self.assertEqual(self.run_bridge()["status"], "completed")
        self.assertEqual(run_crm_checkin_bridge(), {"status": "not_yet", "reason": "throttled"})

    def test_reward_gate_pays_nothing_before_active_from_now_or_on_retry(self):
        self.registration("member@example.test", guest="gst-4")
        self.run_bridge()
        receipt = VolunteerSourceReceipt.objects.get(origin="luma")
        self.assertEqual((receipt.status, receipt.error), ("recorded", "reward_inactive"))
        self.assertTrue(VolunteerAttendance.objects.filter(user=self.member).exists())
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_ATTEND_REWARD_ACTIVE_FROM="2020-01-01T00:00:00Z"):
            call_command("retry_volunteer_receipts", stdout=StringIO())
        self.assertFalse(Ledger.objects.filter(user=self.member).exists())

    @override_settings(COMMUNITY_CHAT_VOLUNTEER_ATTEND_REWARD_ACTIVE_FROM="2020-01-01T00:00:00Z")
    def test_reward_gate_pays_first_event_from_active_from(self):
        self.registration("member@example.test", guest="gst-5")
        self.run_bridge()
        receipt = VolunteerSourceReceipt.objects.get(origin="luma")
        self.assertEqual(receipt.status, "processed", receipt.error)
        self.assertTrue(Ledger.objects.filter(user=self.member).exists())

    @override_settings(COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_ENABLED=False)
    def test_with_auto_sync_off_the_manual_sync_pays_as_before(self):
        record_luma_guest(user=self.member, event_id="evt-live",
                          guest={"id": "gst-manual", "checked_in_at": self.recent.isoformat()})
        receipt = VolunteerSourceReceipt.objects.get(origin="luma")
        self.assertEqual(receipt.status, "processed", receipt.error)
        self.assertTrue(Ledger.objects.filter(user=self.member).exists())

    def test_check_in_before_active_from_is_not_paid(self):
        self.registration("member@example.test", guest="gst-6")
        later = (timezone.now() - timedelta(minutes=30)).isoformat()
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_ATTEND_REWARD_ACTIVE_FROM=later):
            self.run_bridge()
        self.assertEqual(VolunteerSourceReceipt.objects.get(origin="luma").error, "reward_inactive")
        self.assertFalse(Ledger.objects.filter(user=self.member).exists())

    def test_row_error_gives_partial_and_replays_the_failed_page(self):
        first = self.registration("member@example.test", guest="gst-7")
        second_user = self.user("second", "h")
        second = self.registration("second@example.test", guest="gst-8")
        real = checkins._ingest

        def flaky(row, user_id):
            if row["pk"] == first.pk:
                raise IntegrityError("synthetic")
            return real(row, user_id)

        with patch.object(checkins, "_ingest", side_effect=flaky):
            result = self.run_bridge()
        self.assertEqual(result["status"], "partial")
        self.assertEqual((result["bridged"], result["row_errors"]), (1, {"IntegrityError": 1}))
        state = BadgeRuleState.objects.get(community=COMMUNITY, rule_id=BRIDGE_RULE_ID)
        self.assertIsNone(state.cursor_pk)
        self.assertEqual(state.last_error_code, "IntegrityError")
        self.assertTrue(VolunteerAttendance.objects.filter(user=second_user).exists())
        self.run_bridge()
        state.refresh_from_db()
        self.assertEqual(state.cursor_pk, str(max((first, second), key=lambda r: (r.updated_at, r.pk)).pk))
        self.assertTrue(VolunteerAttendance.objects.filter(user=self.member).exists())
        self.assertEqual(VolunteerAttendance.objects.count(), 2)

    def test_page_error_gives_partial_and_never_raises(self):
        self.registration("member@example.test")
        with patch.object(checkins, "_page", side_effect=OperationalError("synthetic")):
            result = self.run_bridge()
        self.assertEqual(result, {"status": "partial", "bridged": 0, "skipped": {},
                                  "row_errors": {"OperationalError": 1}})

    def test_cursor_and_cap(self):
        for index in range(3):
            user = self.user(f"capped{index}", "ijk"[index])
            self.registration(f"capped{index}@example.test", guest=f"cap-{index}", user=user)
        with patch.object(checkins, "PAGE_SIZE", 2):
            first = run_crm_checkin_bridge()
            # A full page releases the throttle so the next tick continues.
            second = run_crm_checkin_bridge()
            third = run_crm_checkin_bridge()
        self.assertEqual((first["bridged"], second["bridged"]), (2, 1))
        self.assertEqual(third, {"status": "not_yet", "reason": "throttled"})
        self.assertEqual(VolunteerAttendance.objects.count(), 3)

    def test_matching_query_budget_is_flat(self):
        def rows(count):
            created = []
            for index in range(count):
                self.user(f"budget{count}x{index}")
                created.append(self.registration(f"budget{count}x{index}@example.test", guest=f"b{count}{index}"))
            return list(EventRegistration.objects.filter(pk__in=[row.pk for row in created])
                        .values(*checkins.REGISTRATION_FIELDS))

        small, large = rows(2), rows(8)
        with CaptureQueriesContext(connection) as few:
            match_registrations(small)
        with CaptureQueriesContext(connection) as many:
            result = match_registrations(large)
        self.assertEqual(len(few), len(many))
        self.assertLessEqual(len(many), 4)
        self.assertTrue(all(isinstance(value, int) for value in result.values()))

    def test_verified_checkins_reads_both_sources_and_dedupes(self):
        self.registration("member@example.test", event=self.old_event, at=self.history, guest="old")
        VolunteerAttendance.objects.create(community=COMMUNITY, user=self.member, event_id="evt-old",
                                           checked_in_at=self.history + timedelta(minutes=10), source_id="manual")
        VolunteerAttendance.objects.create(community=COMMUNITY, user=self.member, event_id="evt-live",
                                           checked_in_at=self.recent, source_id="manual-2")
        items = verified_checkins([self.member.pk])
        self.assertEqual([(item.event_id, item.source) for item in items], [("evt-old", "crm"), ("evt-live", "attendance")])
        self.assertEqual(checkin_counts([self.member.pk]), {self.member.pk: 2})
        self.assertEqual(checkin_counts([self.member.pk], until=self.recent), {self.member.pk: 1})
        self.assertEqual(len(verified_checkins()), 2)
        self.assertEqual(verified_checkins([]), [])

    def test_history_is_read_in_bounded_keyset_chunks(self):
        events = [CrmEvent.objects.create(luma_event_id=f"evt-chunk-{index}", name="Synthetic chunk")
                  for index in range(5)]
        for index, event in enumerate(events):
            self.registration("member@example.test", event=event, at=self.history + timedelta(minutes=index),
                              guest=f"chunk-{index}")
            VolunteerAttendance.objects.create(community=COMMUNITY, user=self.member, event_id=f"att-{index}",
                                               checked_in_at=self.recent, source_id=f"chunk-{index}")
        whole = [(item.event_id, item.source) for item in verified_checkins()]
        with patch.object(checkins, "HISTORY_CHUNK", 2), CaptureQueriesContext(connection) as queries:
            chunked = [(item.event_id, item.source) for item in verified_checkins()]
        self.assertEqual(chunked, whole)
        self.assertEqual(len(chunked), 10)
        reads = [query["sql"] for query in queries.captured_queries
                 if "crm_eventregistration" in query["sql"] or "volunteerattendance" in query["sql"]]
        reads = [sql for sql in reads if sql.lstrip().upper().startswith("SELECT") and "ORDER BY" in sql.upper()]
        self.assertGreaterEqual(len(reads), 6)
        self.assertTrue(all("LIMIT" in sql.upper() for sql in reads), reads)

    def test_scan_attendance_uses_a_typed_cursor(self):
        rows = [VolunteerAttendance.objects.create(community=COMMUNITY, user=self.member, event_id=f"e{index}",
                                                   checked_in_at=self.recent, source_id=f"s{index}")
                for index in range(3)]
        ordered = sorted(rows, key=lambda row: row.pk)
        page = checkins.scan_attendance(after_at=self.recent, after_pk=str(ordered[0].pk))
        self.assertEqual([item.pk for item in page], [row.pk for row in ordered[1:]])
        self.assertEqual(len(checkins.scan_attendance(after_at=self.recent)), 3)
