"""The daily badge job (02 §7) and the digest builder (02 §8.1), against the database."""

from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.core.cache import cache
from django.db import IntegrityError, connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from community_chat.tests.badge_rule_support import SETTINGS, badge_rows, make_user
from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges import daily, digest
from community_chat.volunteer.badges.rules import REGISTRY
from community_chat.volunteer.models import BadgeDigestRun, BadgeRuleState, VolunteerAttendance, VolunteerSourceReceipt
from core.scheduling import runner_failed

# 29 Nov 2026: 07:30 and 10:30 in Melbourne (UTC+11).
MORNING = datetime(2026, 11, 28, 20, 30, tzinfo=dt_timezone.utc)
LATE = datetime(2026, 11, 28, 23, 30, tzinfo=dt_timezone.utc)
YESTERDAY = datetime(2026, 11, 28, 2, 0, tzinfo=dt_timezone.utc)   # 13:00 on 28 Nov in Melbourne
FLAGS = dict(SETTINGS, COMMUNITY_CHAT_BADGES_DAILY_ENABLED=True, COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=False,
             COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_FROM="2026-06-01",
             COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test")


def attend(user, at, event_id=None, *, recorded_at=None):
    row = VolunteerAttendance.objects.create(
        community=community_id(), user=user, event_id=event_id or f"evt-{user.pk}", checked_in_at=at,
        source_id=f"luma:{user.pk}:{at.isoformat()}",
    )
    VolunteerAttendance.objects.filter(pk=row.pk).update(updated_at=recorded_at or at)
    return row


def engine_receipts():
    return VolunteerSourceReceipt.objects.filter(origin="volunteer_badges")


@override_settings(**FLAGS)
class DailyJobTests(TestCase):
    def setUp(self):
        cache.delete(daily.LOCK_KEY)
        self.addCleanup(cache.delete, daily.LOCK_KEY)
        # These tests cover the rules and the report. The delivery-row step
        # (B8) is covered in test_badge_delivery, with recipients set up.
        patcher = mock.patch.object(daily, "delivery_enabled", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_job(self, now=MORNING):
        result = daily.run_badge_daily(now=now)
        self.assertFalse(runner_failed(result), result)
        return result

    def test_shadow_qualification_survives_a_late_report_and_recovers_on_the_last_page(self):
        rule = REGISTRY["events.first_checkin"]
        for _ in range(2):
            attend(make_user(), YESTERDAY)
        day = LATE.astimezone(daily.MELBOURNE).date()
        with mock.patch.object(daily, "ordered_rules", return_value=[rule]), mock.patch.object(rule, "row_cap", 1):
            with mock.patch.object(rule, "scan", side_effect=RuntimeError("temporary")):
                self.assertEqual(self.run_job(LATE)["rules_pending"], [rule.id])
            report = BadgeDigestRun.objects.get(community=community_id(), local_date=day)
            self.assertTrue(report.complete)
            self.assertEqual(report.payload["shadow_completed"], {})
            self.assertEqual(self.run_job(LATE + timedelta(minutes=1))["rules_pending"], [rule.id])
            report.refresh_from_db()
            self.assertEqual(report.payload["shadow_completed"], {})
            self.assertEqual(self.run_job(LATE + timedelta(minutes=2))["rules_pending"], [])
            report.refresh_from_db()
            self.assertEqual(report.payload["shadow_completed"], {rule.id: rule.version})
            self.assertEqual(self.run_job(LATE + timedelta(minutes=3))["status"], "already_ran")
        self.assertEqual(BadgeDigestRun.objects.filter(local_date=day).count(), 1)

    def test_paused_and_live_rules_do_not_accrue_shadow_completion(self):
        rule = REGISTRY["events.first_checkin"]
        BadgeRuleState.objects.create(community=community_id(), rule_id=rule.id, rule_version=rule.version,
                                      initialised_at=MORNING, live_from=YESTERDAY, cursor_at=YESTERDAY, cursor_mode="live")
        with mock.patch.object(daily, "ordered_rules", return_value=[rule]):
            self.run_job(MORNING)
            with self.settings(COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=True):
                self.run_job(MORNING + timedelta(days=1))
        for payload in BadgeDigestRun.objects.values_list("payload", flat=True):
            self.assertEqual(payload["shadow_completed"], {})

    def test_shadow_run_writes_no_receipts_and_takes_no_locks(self):
        member = make_user()
        attend(member, YESTERDAY)
        with CaptureQueriesContext(connection) as queries:
            result = self.run_job()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual((result["mode"], result["digest"]), ("shadow", "built"))
        self.assertEqual(result["counts"], {"would_award": 1})
        self.assertFalse(engine_receipts().exists())
        self.assertFalse([q for q in queries.captured_queries if "FOR UPDATE" in q["sql"].upper()])
        run = BadgeDigestRun.objects.get(community=community_id())
        self.assertTrue(run.complete)
        shadow = run.payload["sections"]["would_have_awarded"]
        self.assertEqual(shadow["groups"], [dict(badge_id="hello.attend", total=1,
                                                 members=[dict(user_id=member.pk, tier=None)])])
        self.assertEqual(run.payload["people"][str(member.pk)]["profile_id"], str(member.community_chat_profile_id))
        self.assertNotIn("@", repr(run.payload))
        # Every daily rule got a cursor row, initialised at the start of the previous day
        # (the backfill-only approval_history never runs here).
        states = BadgeRuleState.objects.filter(community=community_id(), rule_id__in=list(REGISTRY))
        self.assertEqual(states.count(), len(daily.ordered_rules()))
        self.assertFalse(states.filter(rule_id="approval_history").exists())
        self.assertEqual(set(states.values_list("cursor_mode", flat=True)), {"shadow"})

    def test_first_report_covers_one_day_not_all_history(self):
        member = make_user()
        attend(member, YESTERDAY - timedelta(days=10))
        result = self.run_job()
        self.assertEqual(result["counts"], {})

    def test_before_seven_and_a_second_call_the_same_day(self):
        self.assertEqual(daily.run_badge_daily(now=MORNING - timedelta(hours=1)), {"status": "not_yet"})
        self.assertEqual(self.run_job()["status"], "completed")
        self.assertEqual(self.run_job(), {"status": "already_ran"})
        self.assertEqual(self.run_job(MORNING + timedelta(hours=1)), {"status": "already_ran"})

    def test_overlapping_ticks_are_busy(self):
        cache.add(daily.LOCK_KEY, 1, 60)
        self.assertEqual(self.run_job(), {"status": "busy"})
        self.assertFalse(BadgeDigestRun.objects.exists())

    def test_a_raising_rule_is_partial_and_other_rules_move_on(self):
        attend(make_user(), YESTERDAY)
        broken = REGISTRY["founder.pulse_shared"]
        with mock.patch.object(type(broken), "scan", side_effect=ValueError("boom")):
            result = self.run_job(LATE)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["rule_errors"], {"founder.pulse_shared": "ValueError"})
        state = BadgeRuleState.objects.get(community=community_id(), rule_id="founder.pulse_shared")
        self.assertEqual(state.last_error_code, "ValueError")
        moved = BadgeRuleState.objects.get(community=community_id(), rule_id="events.first_checkin")
        self.assertIsNotNone(moved.cursor_pk)
        self.assertEqual(BadgeDigestRun.objects.get().payload["needs_attention"]["rule_errors"],
                         {"founder.pulse_shared": "ValueError"})

    def test_a_failed_page_is_replayed_even_after_the_digest_was_built(self):
        first, second = make_user(), make_user()
        attend(first, YESTERDAY)
        last = attend(second, YESTERDAY + timedelta(minutes=1))
        rule = REGISTRY["events.first_checkin"]
        BadgeRuleState.objects.create(
            community=community_id(), rule_id=rule.id, rule_version=rule.version, initialised_at=MORNING,
            cursor_at=YESTERDAY - timedelta(days=1), live_from=YESTERDAY - timedelta(days=1),
        )
        real = daily._write_hit

        def flaky(rule_, hit, user):
            if hit.user_id == first.pk:
                raise IntegrityError("synthetic")
            return real(rule_, hit, user)

        with self.settings(COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=True), \
                mock.patch.object(daily, "_write_hit", side_effect=flaky):
            result = self.run_job(LATE)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["row_errors"], {"IntegrityError": 1})
        self.assertEqual(result["counts"], {"created": 1})
        state = BadgeRuleState.objects.get(community=community_id(), rule_id=rule.id)
        self.assertIsNone(state.cursor_pk)
        self.assertEqual(list(badge_rows("hello.attend").values_list("actor_id", flat=True)), [second.pk])
        report = BadgeDigestRun.objects.get()
        self.assertTrue(report.complete)
        with self.settings(COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=True):
            result = self.run_job(LATE + timedelta(minutes=1))
            self.assertEqual(self.run_job(LATE + timedelta(minutes=2)), {"status": "already_ran"})
        state.refresh_from_db()
        self.assertEqual(state.cursor_pk, str(last.pk))
        self.assertEqual((result["counts"]["created"], result["digest"]), (1, "already_built"))
        self.assertCountEqual(badge_rows("hello.attend").values_list("actor_id", flat=True), [first.pk, second.pk])
        self.assertEqual(BadgeDigestRun.objects.count(), 1)

    @override_settings(COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=True)
    def test_late_checkin_is_awarded_after_a_pause_using_original_date(self):
        rule = REGISTRY["events.first_checkin"]
        first, late = make_user(), make_user()
        attend(first, YESTERDAY)
        cutover = YESTERDAY - timedelta(hours=1)
        BadgeRuleState.objects.create(
            community=community_id(), rule_id=rule.id, rule_version=rule.version,
            initialised_at=MORNING, cursor_at=cutover, live_from=cutover,
        )
        self.assertEqual(self.run_job()["counts"]["created"], 1)
        before = BadgeRuleState.objects.get(rule_id=rule.id)
        old_checkin = cutover - timedelta(days=14)
        attend(late, old_checkin, recorded_at=MORNING + timedelta(hours=3))
        with self.settings(COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=False):
            self.run_job(MORNING + timedelta(days=1))
        after_pause = BadgeRuleState.objects.get(pk=before.pk)
        self.assertEqual((after_pause.cursor_at, after_pause.cursor_pk), (before.cursor_at, before.cursor_pk))
        self.assertFalse(badge_rows("hello.attend").filter(actor=late).exists())
        self.assertEqual(self.run_job(MORNING + timedelta(days=2))["counts"]["created"], 1)
        award = badge_rows("hello.attend").get(actor=late)
        self.assertEqual(award.metadata["awarded_on"], daily.local_date(old_checkin).isoformat())

    def _queries_for(self, rows):
        BadgeRuleState.objects.all().delete()
        BadgeDigestRun.objects.all().delete()
        from django.contrib.auth import get_user_model

        users = get_user_model().objects.bulk_create([
            get_user_model()(email=f"bulk{rows}-{index}@example.test", first_name="Bulk")
            for index in range(rows)
        ])
        VolunteerAttendance.objects.bulk_create([
            VolunteerAttendance(community=community_id(), user=user, event_id=f"evt-bulk-{rows}",
                                checked_in_at=YESTERDAY + timedelta(seconds=index), source_id=f"bulk:{rows}:{index}")
            for index, user in enumerate(users)
        ])
        with CaptureQueriesContext(connection) as queries:
            result = self.run_job(LATE)
        self.assertEqual(result["digest"], "built")
        return len(queries.captured_queries), result

    def test_building_a_report_prunes_rows_past_retention(self):
        today = MORNING.astimezone(daily.MELBOURNE).date()
        old = BadgeDigestRun.objects.create(community=community_id(), local_date=today - timedelta(days=31),
                                            mode="shadow", payload={}, complete=True)
        kept = BadgeDigestRun.objects.create(community=community_id(), local_date=today - timedelta(days=30),
                                             mode="shadow", payload={}, complete=True)
        elsewhere = BadgeDigestRun.objects.create(community="another-community", local_date=old.local_date,
                                                  mode="shadow", payload={}, complete=True)
        self.assertEqual(self.run_job()["digest"], "built")
        self.assertFalse(BadgeDigestRun.objects.filter(pk=old.pk).exists())
        self.assertTrue(BadgeDigestRun.objects.filter(pk__in=[kept.pk, elsewhere.pk]).count() == 2)

    def test_last_hit_moves_only_when_a_hit_is_new(self):
        from community_chat.volunteer.badges import keys
        from community_chat.volunteer.badges.rules.base import Hit, reason_for

        holder, newcomer = make_user(), make_user()
        VolunteerSourceReceipt.objects.create(
            community=community_id(), source_key=keys.grant_key(holder.pk, "hello.attend"), origin=keys.ORIGIN,
            kind=keys.GRANT_KIND, actor=holder, status=keys.AWARDED, occurred_at=YESTERDAY,
            metadata={"badge_id": "hello.attend", "source": "auto"},
        )
        rule = REGISTRY["events.first_checkin"]

        def hit(user):
            return Hit(user.pk, "hello.attend", None, YESTERDAY, f"test.row:{user.pk}", reason_for("hello.attend"))

        until = MORNING - timedelta(hours=8)
        with mock.patch.object(type(rule), "scan", return_value=([hit(holder)], None, False)):
            daily.run_rule(rule, now=MORNING, until=until, auto_grant=False, tally=daily._Tally())
        state = BadgeRuleState.objects.get(community=community_id(), rule_id=rule.id)
        self.assertIsNone(state.last_hit_at)
        later = MORNING + timedelta(minutes=5)
        with mock.patch.object(type(rule), "scan", return_value=([hit(holder), hit(newcomer)], None, False)):
            daily.run_rule(rule, now=later, until=until, auto_grant=False, tally=daily._Tally())
        state.refresh_from_db()
        self.assertEqual(state.last_hit_at, later)

    def test_query_count_is_flat_with_ten_or_a_thousand_rows(self):
        small, small_result = self._queries_for(10)
        large, large_result = self._queries_for(1000)
        self.assertEqual(small_result["counts"], {"would_award": 10})
        self.assertEqual(large_result["counts"], {"would_award": 500})
        # The rules that page 1000 rows (or members) at a 500 row cap: two attendance rules and the
        # anniversary state rule.
        capped = ["events.first_checkin", "community.member_anniversary", "events.checked_in"]
        self.assertEqual(sorted(large_result["rules_pending"]), sorted(capped))
        self.assertEqual(sorted(BadgeDigestRun.objects.get().payload["built_late"]), sorted(capped))
        self.assertEqual(small, large)
        rows = BadgeDigestRun.objects.get().payload["sections"]["would_have_awarded"]["groups"][0]
        self.assertEqual((rows["total"], len(rows["members"])), (500, digest.SECTION_CAP))

    def test_the_digest_waits_for_catch_up_until_ten(self):
        for index in range(3):
            attend(make_user(), YESTERDAY + timedelta(minutes=index))
        rule = REGISTRY["events.first_checkin"]
        with mock.patch.object(type(rule), "row_cap", 2):
            first = self.run_job()
            self.assertEqual((first["status"], first["digest"]), ("partial", "pending"))
            second = self.run_job(MORNING + timedelta(minutes=1))
        self.assertEqual((second["status"], second["digest"]), ("completed", "built"))
        run = BadgeDigestRun.objects.get()
        self.assertEqual(run.payload["sections"]["would_have_awarded"]["total"], 3)
        self.assertEqual(run.payload["built_late"], [])

    def test_auto_grant_without_live_from_stays_shadow(self):
        attend(make_user(), YESTERDAY)
        with self.settings(COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=True):
            result = self.run_job()
        self.assertEqual((result["mode"], result["reason"]), ("shadow", "no_rule_live"))
        self.assertFalse(engine_receipts().exists())

    def test_live_from_rewinds_once_and_grants_the_gap(self):
        member = make_user()
        live_from = YESTERDAY - timedelta(days=5)
        attend(member, YESTERDAY - timedelta(days=3))          # after T, before switch-on
        rule = REGISTRY["events.first_checkin"]
        BadgeRuleState.objects.create(community=community_id(), rule_id=rule.id, rule_version=1,
                                      initialised_at=MORNING - timedelta(days=20), cursor_at=YESTERDAY,
                                      cursor_pk=None, live_from=live_from)
        with self.settings(COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=True):
            result = self.run_job()
        self.assertEqual((result["mode"], result["counts"]), ("live", {"created": 1}))
        self.assertNotIn("reason", result)
        grant = badge_rows("hello.attend").get(actor_id=member.pk)
        self.assertEqual(grant.metadata["awarded_on"], "2026-11-25")
        self.assertEqual(grant.metadata["source"], "auto")
        state = BadgeRuleState.objects.get(community=community_id(), rule_id=rule.id)
        self.assertEqual(state.cursor_mode, "live")
        run = BadgeDigestRun.objects.get()
        self.assertEqual(run.mode, "live")
        self.assertEqual(run.payload["sections"]["new_badges"]["total"], 1)
        self.assertIn("founder.pulse_shared", run.payload["needs_attention"]["rules_in_shadow"])
        # Clearing live_from takes the rule back to shadow without moving the cursor.
        BadgeRuleState.objects.filter(pk=state.pk).update(live_from=None)
        state.refresh_from_db()
        self.assertFalse(daily.apply_mode(state, auto_grant=True))
        self.assertEqual(state.cursor_mode, "shadow")

    def test_no_delivery_rows_are_created_while_delivery_is_off(self):
        from roo.models import StaffDigestDelivery

        attend(make_user(), YESTERDAY)
        self.run_job()
        self.assertFalse(StaffDigestDelivery.objects.exists())


@override_settings(**FLAGS)
class DigestWindowTests(TestCase):
    def grant(self, user, badge_id, at, source="approval", **metadata):
        row = VolunteerSourceReceipt.objects.create(
            community=community_id(), origin="volunteer_badges", kind="badge_grant", actor_id=user.pk,
            source_key=f"volunteer-badge:{user.pk}:{badge_id}", status="awarded", occurred_at=at,
            metadata=dict(badge_id=badge_id, source=source, awarded_on=at.date().isoformat(), **metadata),
        )
        return row

    def test_each_grant_appears_in_exactly_one_report(self):
        day_one = datetime(2026, 11, 27, 20, 5, tzinfo=dt_timezone.utc)     # 07:05 on 28 Nov
        digest.build_digest(day_one.date() + timedelta(days=1), now=day_one)
        afternoon = datetime(2026, 11, 28, 4, 0, tzinfo=dt_timezone.utc)    # 15:00 on 28 Nov
        morning = datetime(2026, 11, 28, 20, 5, tzinfo=dt_timezone.utc)     # 07:05 on 29 Nov
        approved, ruled, backfilled = make_user(), make_user(), make_user()
        self.grant(approved, "event.crew", afternoon)
        self.grant(ruled, "hello.attend", morning - timedelta(minutes=1), source="auto")
        self.grant(backfilled, "hello.intro", afternoon, source="backfill", evidence_sha256="ab" * 32)
        today = digest.build_digest(datetime(2026, 11, 29).date(), now=morning)
        sections = today.payload["sections"]
        listed = sorted(member["user_id"] for group in sections["new_badges"]["groups"] for member in group["members"])
        self.assertEqual(listed, sorted([approved.pk, ruled.pk]))
        self.assertEqual(sections["catch_up"], [dict(plan="ab" * 6, badges=1, members=1)])
        tomorrow = digest.build_digest(datetime(2026, 11, 30).date(), now=morning + timedelta(days=1))
        self.assertEqual(tomorrow.payload["sections"]["new_badges"]["total"], 0)
        _, blocks = digest.render_blocks(today, {"source": "owner"})
        self.assertNotIn("@", repr(blocks))

    def test_waiting_and_revoked_sections(self):
        member, nominee = make_user(), make_user()
        now = datetime(2026, 11, 28, 20, 5, tzinfo=dt_timezone.utc)
        VolunteerSourceReceipt.objects.create(
            community=community_id(), origin="volunteer_badges", kind="badge_proposal", actor_id=nominee.pk,
            source_key=f"volunteer-badge-proposal:{nominee.pk}:build.bug:1", status="proposed", occurred_at=now,
            metadata=dict(badge_id="build.bug", nominated_by=member.pk),
        )
        row = self.grant(member, "security.scan", now - timedelta(days=3), source="auto", revoked_reason="refunded")
        VolunteerSourceReceipt.objects.filter(pk=row.pk).update(status="revoked", updated_at=now - timedelta(hours=2))
        run = digest.build_digest(now.date() + timedelta(days=1), now=now)
        sections = run.payload["sections"]
        self.assertEqual(sections["waiting"]["rows"][0]["nominated_by"], "Committee")
        self.assertEqual(sections["revoked"]["rows"], [dict(user_id=member.pk, badge_id="security.scan",
                                                            reason="refunded")])
