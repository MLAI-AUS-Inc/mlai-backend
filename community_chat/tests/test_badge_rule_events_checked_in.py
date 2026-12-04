"""Rule ``events.checked_in`` (``event.regular``, tiers 5, 10, 25 and 50)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.tests.test_badge_rule_events_first_checkin import attendance
from community_chat.volunteer.badges.rules import REGISTRY


def seed(user, at, count=4):
    return [attendance(user, at - timedelta(days=7 * (index + 1))) for index in range(count)]


@override_settings(**SETTINGS, COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_FROM="2026-06-01")
class CheckedInRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["events.checked_in"]
    expected_tier = 5
    scan_from = BASE - timedelta(days=1)
    query_budget = 12

    def create(self, user, at):
        seed(user, at)
        return attendance(user, at)

    def test_four_events_are_not_enough(self):
        member = make_user()
        seed(member, BASE, count=3)
        attendance(member, BASE)
        self.assertEqual(self.scan()[0], [])

    def test_a_removed_check_in_revokes_the_tier(self):
        from community_chat.volunteer.models import VolunteerAttendance

        member = make_user()
        pks = seed(member, BASE)
        attendance(member, BASE)
        live_engine(self.rule)
        VolunteerAttendance.objects.filter(pk=pks[0]).delete()
        f.reverse(self.rule)
        self.assertEqual(f.held_row("event.regular", member, 5).metadata["revoked_reason"], "attendance_removed")
