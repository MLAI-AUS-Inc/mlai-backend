"""Rule ``mentoring.mentee_distinct_mentors`` (``mentee.variety``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    held, held_row, mentor, reverse,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MenteeDistinctMentorsRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentee_distinct_mentors"]
    scan_from = BASE - timedelta(days=1)
    query_budget = 6

    def create(self, user, at):
        held(mentor(), user, at - timedelta(days=30))
        held(mentor(), user, at - timedelta(days=29))
        return held(mentor(), user, at).pk

    def test_the_same_mentor_twice_is_one(self):
        member, profile = make_user(), mentor()
        held(profile, member, BASE - timedelta(days=30))
        held(mentor(), member, BASE - timedelta(days=29))
        held(profile, member, BASE)
        self.assertEqual(self.scan()[0], [])

    def test_a_no_show_drops_a_mentor_and_reverses(self):
        from mentoring.models import MentorSessionFeedback

        member = make_user()
        self.create(member, BASE)
        live_engine(self.rule)
        first = MentorSessionFeedback.objects.filter(session__founder=member).order_by("rated_at").first()
        MentorSessionFeedback.objects.filter(pk=first.pk).update(rating="no_show")
        reverse(self.rule)
        self.assertEqual(held_row("mentee.variety", member).status, "revoked")
