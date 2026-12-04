"""Rule ``founder.daily_research_week`` (``research.daily``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class DailyResearchWeekRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.daily_research_week"]
    query_budget = 6

    def create(self, user, at):
        return f.research(user, at - timedelta(days=7)).pk

    def test_true_seven_days_after_it_was_made(self):
        member = make_user()
        f.research(member, BASE)
        self.assertEqual(self.scan(until=BASE + timedelta(days=7))[0], [])
        hits = self.scan(until=BASE + timedelta(days=7, seconds=1))[0]
        self.assertEqual([(hit.user_id, hit.became_true_at) for hit in hits], [(member.pk, BASE + timedelta(days=7))])

    def test_paused_or_disabled_automations_never_count(self):
        f.research(make_user(), BASE, status="paused")
        f.research(make_user(), BASE, status="disabled")
        self.assertEqual(self.scan()[0], [])
