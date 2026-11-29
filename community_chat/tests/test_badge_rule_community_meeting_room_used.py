"""Rule ``community.meeting_room_used`` (``room.booked``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MeetingRoomUsedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.meeting_room_used"]
    query_budget = 6

    def create(self, user, at):
        return f.meeting_room(user, at).pk

    def test_cancelled_and_not_yet_ended_bookings_never_count(self):
        f.meeting_room(make_user(), BASE, status="cancelled")
        f.meeting_room(make_user(), BASE + timedelta(days=60))
        self.assertEqual(self.scan()[0], [])
