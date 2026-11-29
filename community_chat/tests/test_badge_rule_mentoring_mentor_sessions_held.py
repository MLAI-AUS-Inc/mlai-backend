"""Rule ``mentoring.mentor_sessions_held`` (``mentor.many``, tiers 10, 25 and 50)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    feedback, held, held_row, mentor, reverse, session,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def seed(profile, at, founders=3, each=3):
    for index in range(founders):
        founder = make_user("founder")
        for repeat in range(each):
            held(profile, founder, at - timedelta(days=30 + index * 3 + repeat))


@override_settings(**SETTINGS)
class MentorSessionsHeldRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentor_sessions_held"]
    expected_tier = 10
    scan_from = BASE - timedelta(days=1)
    query_budget = 6

    def create(self, user, at):
        profile = mentor(user)
        seed(profile, at)
        return held(profile, make_user("founder"), at).pk

    def test_at_most_three_sessions_per_founder_count(self):
        profile = mentor()
        seed(profile, BASE)
        founder = type(profile.user).objects.filter(mentor_sessions__mentor=profile).first()
        held(profile, founder, BASE)                     # a fourth session with the same founder
        self.assertEqual(self.scan()[0], [])

    def test_no_show_sessions_never_count(self):
        profile = mentor()
        seed(profile, BASE)
        feedback(session(profile, make_user(), BASE), BASE, rating="no_show")
        self.assertEqual(self.scan()[0], [])

    def test_a_changed_rating_revokes_the_tier(self):
        from mentoring.models import MentorSessionFeedback

        member = make_user()
        pk = self.create(member, BASE)
        live_engine(self.rule)
        MentorSessionFeedback.objects.filter(pk=pk).update(rating="no_show")
        reverse(self.rule)
        self.assertEqual(held_row("mentor.many", member, 10).metadata["revoked_reason"], "rating_changed")
