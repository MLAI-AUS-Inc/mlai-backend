"""Rule ``mentoring.mentor_repeat`` (``mentor.repeat``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    feedback, held, held_row, mentor, reverse, session,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def seed(profile, at, ratings=("happy", "neutral")):
    """Two earlier held sessions with distinct founders, in an earlier month than ``at``."""
    for index, rating in enumerate(ratings):
        held(profile, make_user("founder"), at - timedelta(days=40 - index), rating=rating)


@override_settings(**SETTINGS)
class MentorRepeatRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentor_repeat"]
    scan_from = BASE - timedelta(days=1)
    query_budget = 6

    def create(self, user, at):
        profile = mentor(user)
        seed(profile, at)
        return held(profile, make_user("founder"), at, rating="sad").pk

    def test_needs_three_distinct_mentees(self):
        profile = mentor()
        founder = make_user()
        held(profile, founder, BASE - timedelta(days=40))
        held(profile, founder, BASE - timedelta(days=39))
        held(profile, make_user(), BASE)
        self.assertEqual(self.scan()[0], [])

    def test_needs_two_months(self):
        profile = mentor()
        for minutes in range(3):
            held(profile, make_user(), BASE + timedelta(minutes=minutes))
        self.assertEqual(self.scan()[0], [])

    def test_needs_two_good_ratings(self):
        profile = mentor()
        seed(profile, BASE, ratings=("sad", "sad"))
        held(profile, make_user(), BASE, rating="happy")
        self.assertEqual(self.scan()[0], [])

    def test_no_show_and_scanner_feedback_never_count(self):
        profile = mentor()
        seed(profile, BASE)
        feedback(session(profile, make_user(), BASE), BASE, rating="no_show")
        feedback(session(profile, make_user(), BASE + timedelta(minutes=1)), BASE + timedelta(minutes=1), scanner=True)
        self.assertEqual(self.scan()[0], [])

    def test_a_lost_mentee_reverses_the_badge(self):
        from mentoring.models import MentorSessionFeedback

        profile = mentor()
        seed(profile, BASE)
        row = held(profile, make_user(), BASE)
        live_engine(self.rule)
        reverse(self.rule)
        self.assertEqual(held_row("mentor.repeat", profile.user).status, "awarded")
        MentorSessionFeedback.objects.filter(pk=row.pk).update(rating="no_show")
        reverse(self.rule)
        self.assertEqual(held_row("mentor.repeat", profile.user).status, "revoked")
