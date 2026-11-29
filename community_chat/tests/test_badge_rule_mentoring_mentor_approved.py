"""Rule ``mentoring.mentor_approved`` (``mentor.approved``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    mentor,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MentorApprovedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentor_approved"]
    query_budget = 6

    def create(self, user, at):
        return mentor(user, approved_at=at).pk

    def test_pending_and_rejected_mentors_never_count(self):
        mentor()
        mentor(approved_at=BASE, rejected_at=BASE + timedelta(hours=1))
        self.assertEqual(self.scan()[0], [])

    def test_pausing_keeps_the_badge(self):
        from community_chat.volunteer.badges.catalogue import definition

        self.assertFalse(definition("mentor.approved")["reversible"])
        profile = mentor(approved_at=BASE)
        type(profile).objects.filter(pk=profile.pk).update(is_active=False, accepting_bookings=False)
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [profile.user_id])
