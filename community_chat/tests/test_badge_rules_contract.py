"""Database-free contracts for the badge rule registry, cursors and the daily job's shapes."""

from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid4

from django.test import SimpleTestCase, override_settings

from community_chat.volunteer.badges import daily
from community_chat.volunteer.badges.catalogue import badge_catalogue, definition
from community_chat.volunteer.badges.rules import REGISTRY, approval_history, community, events, founder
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
MODULES = {"founder": founder, "events": events, "community": community, "approval_history": approval_history}
BACKFILL_ONLY = {"approval_history"}


class RegistryContractTests(SimpleTestCase):
    def test_first_wave_is_exactly_the_six_rules(self):
        self.assertEqual({rule_id: rule.badge_ids for rule_id, rule in REGISTRY.items()
                          if rule_id not in BACKFILL_ONLY},
                         {rule_id: (badge_id,) for rule_id, badge_id in WAVE_ONE.items()})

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
        self.assertEqual(len(badge_catalogue()), 54)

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
        for badge_id in WAVE_ONE.values():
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
        self.assertEqual(order[:2], ["community.intro_approved", "events.first_checkin"])
        self.assertEqual(sorted(order), sorted(WAVE_ONE))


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
        with mock.patch.object(daily.BadgeDigestRun.objects, "filter", side_effect=RuntimeError("down")):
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
