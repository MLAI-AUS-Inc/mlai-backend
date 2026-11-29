"""Rule ``mentoring.mentor_happy_founders`` (``mentor.thanks``, tiers 5 and 20)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    held, held_row, mentor, reverse,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MentorHappyFoundersRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentor_happy_founders"]
    expected_tier = 5
    scan_from = BASE - timedelta(days=1)
    query_budget = 6

    def create(self, user, at):
        profile = mentor(user)
        for index in range(4):
            held(profile, make_user("founder"), at - timedelta(days=20 + index))
        return held(profile, make_user("founder"), at).pk

    def test_only_great_ratings_from_distinct_founders_count(self):
        profile = mentor()
        repeat = make_user()
        for index in range(3):
            held(profile, make_user(), BASE - timedelta(days=20 + index))
        held(profile, repeat, BASE - timedelta(days=10))
        held(profile, repeat, BASE)                       # the same founder again
        held(profile, make_user(), BASE, rating="neutral")
        self.assertEqual(self.scan()[0], [])

    def test_a_changed_rating_revokes_the_tier(self):
        from mentoring.models import MentorSessionFeedback

        member = make_user()
        pk = self.create(member, BASE)
        live_engine(self.rule)
        MentorSessionFeedback.objects.filter(pk=pk).update(rating="neutral")
        reverse(self.rule)
        self.assertEqual(held_row("mentor.thanks", member, 5).status, "revoked")
