"""Rule ``mentoring.mentor_first_session`` (``mentor.session``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    feedback, held, held_row, mentor, reverse, session,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MentorFirstSessionRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentor_first_session"]
    query_budget = 6

    def create(self, user, at):
        return held(mentor(user, approved_at=at - timedelta(days=30)), make_user("founder"), at).pk

    def test_exclusions(self):
        for rating in ("no_show", ""):
            feedback(session(mentor(), make_user(), BASE), BASE, rating=rating)
        feedback(session(mentor(), make_user(), BASE), BASE, scanner=True)
        feedback(session(mentor(), make_user(), BASE, status="accepted"), BASE)
        own = mentor()
        held(own, own.user, BASE)                                 # booked their own profile
        other = session(mentor(), make_user(), BASE)
        feedback(other, BASE, respondent=make_user())            # not the founder's feedback
        self.assertEqual(self.scan()[0], [])

    def test_only_the_first_session_counts(self):
        profile = mentor()
        held(profile, make_user(), BASE)
        held(profile, make_user(), BASE + timedelta(days=3))
        self.assertEqual(len(self.scan()[0]), 1)
        self.assertEqual(self.scan(after=(BASE + timedelta(days=1), None))[0], [])

    def test_a_rating_changed_to_no_show_reverses_the_badge(self):
        from mentoring.models import MentorSessionFeedback

        profile = mentor()
        row = held(profile, make_user(), BASE)
        live_engine(self.rule)
        MentorSessionFeedback.objects.filter(pk=row.pk).update(rating="no_show")
        reverse(self.rule)
        grant = held_row("mentor.session", profile.user)
        self.assertEqual((grant.status, grant.metadata["revoked_reason"]), ("revoked", "rating_changed"))
