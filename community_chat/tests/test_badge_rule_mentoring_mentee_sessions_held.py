"""Rule ``mentoring.mentee_sessions_held`` (``mentee.done``, tiers 1 and 5)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    feedback, held, held_row, mentor, reverse, session,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MenteeSessionsHeldRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentee_sessions_held"]
    expected_tier = 1
    query_budget = 6

    def create(self, user, at):
        return held(mentor(), user, at).pk

    def test_exclusions(self):
        feedback(session(mentor(), make_user(), BASE), BASE, rating="no_show")
        feedback(session(mentor(), make_user(), BASE), BASE, rating="")
        feedback(session(mentor(), make_user(), BASE), BASE, scanner=True)
        feedback(session(mentor(), make_user(), BASE, status="cancelled"), BASE)
        self.assertEqual(self.scan()[0], [])

    def test_the_fifth_session_reaches_tier_five(self):
        member = make_user()
        for day in range(5):
            held(mentor(), member, BASE + timedelta(days=day))
        self.assertEqual([(hit.tier, hit.became_true_at) for hit in self.scan()[0]],
                         [(1, BASE), (5, BASE + timedelta(days=4))])

    def test_a_no_show_rating_revokes_the_tier(self):
        from mentoring.models import MentorSessionFeedback

        member = make_user()
        row = held(mentor(), member, BASE)
        live_engine(self.rule)
        MentorSessionFeedback.objects.filter(pk=row.pk).update(rating="no_show")
        reverse(self.rule)
        self.assertEqual(held_row("mentee.done", member, 1).status, "revoked")
        self.assertEqual(held_row("mentee.done", member).status, "revoked")
