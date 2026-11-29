"""Database-free contracts for the badge rule registry, cursors and the daily job's shapes."""

from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid4

from django.test import SimpleTestCase, override_settings

from community_chat.volunteer.badges import daily
from community_chat.volunteer.badges.catalogue import badge_catalogue, definition
from community_chat.volunteer.badges.rules import (
    REGISTRY, approval_history, chat, community, events, founder, mentoring, volunteer_work,
)
from community_chat.volunteer.badges.rules.base import Hit, Rule, first_rows, page, reason_for
from community_chat.volunteer.badges.state import cursor_fields, read_cursor
from core.scheduling import runner_failed

WAVE_ONE = {
    "founder.startup_added": "startup.add",
    "founder.first_live_article": "articles.page",
    "founder.security_check_delivered": "security.scan",
    "founder.pulse_shared": "pulse.first",
    "community.intro_approved": "hello.intro",
    "events.first_checkin": "hello.attend",
}
# Wave 2 (B10): the 44 new auto badges of 01 §10.2 and the four existing badges made automatic (01 §10.1).
WAVE_TWO = {
    "work.human_work_first": ("hello.deliver",),
    "work.human_work_six_months": ("hello.steady",),
    "mentoring.mentor_first_session": ("mentor.session",),
    "mentoring.mentor_repeat": ("mentor.repeat",),
    "community.member_onboarded": ("member.onboarded",),
    "community.app_installed": ("app.installed",),
    "community.account_linked": ("account.linked",),
    "community.member_anniversary": ("member.anniversary",),
    "work.volunteer_time_hours": ("volunteer.time",),
    "work.roo_tasks_approved": ("roo.task",),
    "community.helpful_answers_distinct_askers": ("community.answer",),
    "community.chat_days": ("community.regular",),
    "community.boosts_distinct_posts": ("community.boost",),
    "events.checked_in": ("event.regular",),
    "events.discount_redeemed": ("roo.event",),
    "events.hackathon_submissions": ("hack.submit",),
    "community.coworking_days": ("cowork.first", "cowork.regular"),
    "community.meeting_room_used": ("room.booked",),
    "mentoring.mentee_session_accepted": ("mentee.booked",),
    "mentoring.mentee_sessions_held": ("mentee.done",),
    "mentoring.mentee_feedback_given": ("mentee.feedback",),
    "mentoring.mentee_distinct_mentors": ("mentee.variety",),
    "mentoring.mentor_approved": ("mentor.approved",),
    "mentoring.mentor_calendar_connected": ("mentor.calendar",),
    "mentoring.mentor_sessions_held": ("mentor.many",),
    "mentoring.mentor_happy_founders": ("mentor.thanks",),
    "founder.startup_teammates_joined": ("startup.team",),
    "founder.startup_abn_verified": ("startup.abn",),
    "founder.website_github_connected": ("articles.connect",),
    "founder.live_articles": ("articles.many",),
    "founder.article_review_comment": ("articles.review",),
    "founder.article_image_spend": ("articles.image",),
    "founder.pulse_shared_months": ("pulse.streak",),
    "founder.pulse_public": ("pulse.public",),
    "founder.finance_connected": ("pulse.numbers",),
    "founder.pulse_sources_connected": ("pulse.sources",),
    "founder.pulse_document_uploaded": ("pulse.docs",),
    "founder.security_check_repeat": ("security.again",),
    "founder.security_check_upgrade": ("security.upgrade",),
    "founder.daily_research_week": ("research.daily",),
    "founder.ai_connector_linked": ("connector.ai",),
    "community.roo_purchased": ("roo.topup",),
    "community.reward_fulfilled": ("roo.reward",),
    "community.merch_fulfilled": ("merch.first",),
    "community.roo_wardrobe_spend": ("roo.wardrobe",),
    "community.arcade_round_revealed": ("arcade.spin",),
    "community.arcade_top_prize": ("arcade.jackpot",),
}
# Auto+ (B10a): the 5 badges of 01 §10.3, each after a small capture change.
AUTO_PLUS = {
    "community.profile_complete": ("profile.complete",),
    "events.registered": ("event.rsvp",),
    "events.hackathon_team": ("hack.team",),
    "events.health_hack_diagnosis": ("hack.diagnosis",),
    "founder.startup_details_confirmed": ("startup.details",),
}
CHAT = {
    "chat.huddles_shared": ("chat.huddle",),
    "chat.channel_adopted": ("chat.channel",),
    "chat.thread_three_repliers": ("chat.thread",),
    "chat.forum_discussed": ("chat.forum",),
    "chat.canvas_shared": ("chat.canvas",),
    "chat.pulse_comment": ("chat.pulse",),
    "chat.workflow_used": ("chat.workflow",),
    "chat.pr_merged": ("chat.repo",),
}
MODULES = {"chat": chat, "founder": founder, "events": events, "community": community, "mentoring": mentoring,
           "work": volunteer_work, "approval_history": approval_history}
BACKFILL_ONLY = {"approval_history"}


class RegistryContractTests(SimpleTestCase):
    def test_registry_is_exactly_the_first_and_second_waves_and_auto_plus(self):
        self.assertEqual({rule_id: rule.badge_ids for rule_id, rule in REGISTRY.items()
                          if rule_id not in BACKFILL_ONLY},
                         {**{rule_id: (badge_id,) for rule_id, badge_id in WAVE_ONE.items()}, **WAVE_TWO,
                          **AUTO_PLUS, **CHAT})
        self.assertEqual(len(AUTO_PLUS), 5)
        self.assertEqual(len(WAVE_TWO), 47)
        self.assertEqual(sum(len(badges) for badges in WAVE_TWO.values()), 48)

    def test_every_auto_badge_has_its_rule(self):
        auto = {badge_id: entry["rule"] for badge_id, entry in badge_catalogue().items() if entry["mode"] == "auto"}
        self.assertEqual(len(auto), 67)
        for badge_id, rule_id in auto.items():
            self.assertIn(badge_id, REGISTRY[rule_id].badge_ids, badge_id)

    def test_approval_history_is_backfill_only_over_the_approval_badges(self):
        from community_chat.volunteer.badges.approval_links import APPROVAL_LINKS

        rule = REGISTRY["approval_history"]
        self.assertTrue(rule.backfill_only)
        self.assertEqual(set(rule.badge_ids), set(APPROVAL_LINKS.values()))
        for badge_id in rule.badge_ids:
            self.assertEqual((definition(badge_id)["mode"], definition(badge_id)["rule"]), ("approval", None))
        self.assertEqual({rule.id for rule in REGISTRY.values() if rule.backfill_only}, BACKFILL_ONLY)

    def test_rule_prefix_picks_the_module(self):
        for rule_id, rule in REGISTRY.items():
            module = MODULES[rule_id.split(".", 1)[0]]
            self.assertIn(rule, module.RULES, rule_id)

    def test_rules_meet_the_interface(self):
        for rule_id, rule in REGISTRY.items():
            if rule_id in BACKFILL_ONLY:
                continue
            with self.subTest(rule_id):
                self.assertIsInstance(rule, Rule)
                self.assertEqual(rule.id, rule_id)
                self.assertIs(type(rule.version), int)
                self.assertGreaterEqual(rule.version, 1)
                self.assertIn(rule.kind, ("event", "state"))
                self.assertEqual(rule.row_cap, 500)
                self.assertFalse(rule.backfill_only)
                for badge_id in rule.badge_ids:
                    entry = definition(badge_id)
                    self.assertEqual((entry["mode"], entry["rule"], entry["staff_ok"]), ("auto", rule_id, False))
                    reversible = type(rule).reversals is not Rule.reversals
                    self.assertEqual(entry["reversible"], reversible, badge_id)

    def test_new_first_wave_rows_are_founder_journey_and_private(self):
        for badge_id in ("startup.add", "articles.page", "security.scan", "pulse.first"):
            entry = definition(badge_id)
            self.assertEqual((entry["track"], entry["private"], entry["audience"]), ("Founder journey", True, "founder"))
        self.assertEqual(len(badge_catalogue()), 114)

    def test_rewards_rows_map_to_their_own_category(self):
        from community_chat.admin_member_progress_data import badge_category

        rewards = [badge_id for badge_id, entry in badge_catalogue().items() if entry["track"] == "Roo and rewards"]
        self.assertEqual(sorted(rewards), ["arcade.jackpot", "arcade.spin", "merch.first", "roo.reward",
                                           "roo.topup", "roo.wardrobe"])
        for badge_id in rewards:
            self.assertEqual(badge_category(definition(badge_id)["track"]), "rewards")

    def test_cursor_pks_keep_their_type(self):
        integer = REGISTRY["founder.pulse_shared"]
        uuid_rule = REGISTRY["events.first_checkin"]
        at = datetime(2026, 11, 1, tzinfo=dt_timezone.utc)
        self.assertEqual(read_cursor(integer, SimpleNamespace(cursor_at=at, cursor_pk="10")), (at, 10))
        self.assertLess(read_cursor(integer, SimpleNamespace(cursor_at=at, cursor_pk="9"))[1], 10)
        value = uuid4()
        self.assertEqual(read_cursor(uuid_rule, SimpleNamespace(cursor_at=at, cursor_pk=str(value))), (at, value))
        self.assertIsInstance(read_cursor(uuid_rule, SimpleNamespace(cursor_at=at, cursor_pk=str(value)))[1], UUID)
        self.assertEqual(read_cursor(uuid_rule, SimpleNamespace(cursor_at=at, cursor_pk=None)), (at, None))
        self.assertEqual(read_cursor(uuid_rule, SimpleNamespace(cursor_at=at, cursor_pk="")), (at, None))
        self.assertIsNone(read_cursor(uuid_rule, SimpleNamespace(cursor_at=None, cursor_pk=None)))
        self.assertEqual(cursor_fields((at, value)), (at, str(value)))
        self.assertEqual(cursor_fields((at, None)), (at, None))

    def test_public_reasons_come_from_the_template(self):
        for badge_id in [*WAVE_ONE.values(), *(b for badges in [*WAVE_TWO.values(), *AUTO_PLUS.values(), *CHAT.values()] for b in badges)]:
            reason = reason_for(badge_id)
            self.assertTrue(12 <= len(reason) <= 280, badge_id)
            self.assertTrue(reason.startswith(definition(badge_id)["name"] + ": "))
            self.assertNotIn("@", reason)
        self.assertTrue(reason_for("startup.add", 5).endswith("5 reached."))

    def test_paging_helpers(self):
        at = datetime(2026, 11, 1, tzinfo=dt_timezone.utc)
        rows = [dict(pk=index, ts=at, user=index % 2) for index in range(3)]
        self.assertEqual(page(rows, 2, "ts"), (rows[:2], (at, 1), True))
        self.assertEqual(page([], 2, "ts"), ([], None, False))
        self.assertEqual([row["pk"] for row in first_rows(rows, "user", earlier={1})], [0])

    def test_rules_run_in_catalogue_order(self):
        order = [rule.id for rule in daily.ordered_rules()]
        self.assertEqual(order[:4], ["community.intro_approved", "events.first_checkin", "work.human_work_first",
                                     "work.human_work_six_months"])
        self.assertEqual(sorted(order), sorted([*WAVE_ONE, *WAVE_TWO, *AUTO_PLUS, *CHAT]))


class DailyShapeTests(SimpleTestCase):
    @override_settings(COMMUNITY_CHAT_BADGES_DAILY_ENABLED=False)
    def test_disabled(self):
        self.assertEqual(daily.run_badge_daily(), {"status": "disabled"})

    @override_settings(COMMUNITY_CHAT_BADGES_DAILY_ENABLED=True)
    def test_not_yet_before_seven_melbourne(self):
        early = datetime(2026, 11, 28, 19, 59, tzinfo=dt_timezone.utc)   # 06:59 on 29 Nov in Melbourne
        self.assertEqual(daily.run_badge_daily(now=early), {"status": "not_yet"})

    @override_settings(COMMUNITY_CHAT_BADGES_DAILY_ENABLED=True)
    def test_an_unreachable_claim_is_busy_not_failed(self):
        late = datetime(2026, 11, 28, 21, 0, tzinfo=dt_timezone.utc)
        with mock.patch.object(daily.cache, "add", side_effect=RuntimeError("down")):
            result = daily.run_badge_daily(now=late)
        self.assertEqual(result, {"status": "busy", "reason": "claim_unavailable", "error_code": "RuntimeError"})

    def test_no_returned_shape_is_a_failure(self):
        shapes = [
            {"status": "disabled"}, {"status": "not_yet"}, {"status": "already_ran"}, {"status": "busy"},
            {"status": "busy", "reason": "claim_unavailable", "error_code": "RuntimeError"},
            {"status": "partial", "error_code": "OperationalError"},
            {"status": "completed", "mode": "shadow", "rules": 6, "digest": "built", "counts": {"would_award": 3},
             "ineligible": {"staff": 1}, "row_errors": {}, "rule_errors": {}, "rules_pending": []},
            {"status": "partial", "mode": "live", "rules": 6, "digest": "pending", "counts": {"created": 2},
             "ineligible": {}, "row_errors": {"IntegrityError": 1}, "rule_errors": {"founder.pulse_shared": "ValueError"},
             "rules_pending": ["events.first_checkin"], "reason": "no_rule_live"},
        ]
        for shape in shapes:
            self.assertFalse(runner_failed(shape), shape)
        self.assertEqual(daily.delivery_enabled(), False)

    def test_hits_are_frozen_records(self):
        hit = Hit(1, "startup.add", None, datetime(2026, 11, 1, tzinfo=dt_timezone.utc), "x.y:1", reason_for("startup.add"))
        self.assertFalse(hit.propose)
        self.assertIsNone(hit.public_url)
