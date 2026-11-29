"""Rule ``mentoring.mentee_feedback_given`` (``mentee.feedback``)."""


from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    feedback, mentor, session,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MenteeFeedbackGivenRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentee_feedback_given"]
    query_budget = 6

    def create(self, user, at):
        return feedback(session(mentor(), user, at), at, rating="sad").pk

    def test_any_real_rating_counts_including_no_show(self):
        member = make_user()
        feedback(session(mentor(), member, BASE), BASE, rating="no_show")
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [member.pk])

    def test_unrated_scanner_and_other_people_feedback_never_count(self):
        feedback(session(mentor(), make_user(), BASE), BASE, rating="")
        feedback(session(mentor(), make_user(), BASE), BASE, scanner=True)
        feedback(session(mentor(), make_user(), BASE), BASE, respondent=make_user())
        self.assertEqual(self.scan()[0], [])

    def test_the_badge_is_kept_when_the_rating_changes(self):
        from community_chat.volunteer.badges.catalogue import definition
        from community_chat.volunteer.badges.rules.base import Rule

        self.assertFalse(definition("mentee.feedback")["reversible"])
        self.assertIs(type(self.rule).reversals, Rule.reversals)
