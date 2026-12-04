"""Rule ``community.helpful_answers_distinct_askers`` (``community.answer, tiers 1, 5 and 25``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def answer(user, at, asker=None):
    row = f.recognition(user, at, "helpful_answer")
    f.receipt(asker or make_user("asker"), at, origin="relay", kind="helpful", recognition=row)
    return row


@override_settings(**SETTINGS)
class HelpfulAnswersRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.helpful_answers_distinct_askers"]
    expected_tier = 1
    query_budget = 6

    def create(self, user, at):
        return answer(user, at).pk

    def test_the_same_asker_counts_once(self):
        member, asker = make_user(), make_user()
        for day in range(5):
            answer(member, BASE + timedelta(days=day), asker=asker)
        self.assertEqual([hit.tier for hit in self.scan()[0]], [1])
        for day in range(4):
            answer(member, BASE + timedelta(days=10 + day))
        self.assertEqual([hit.tier for hit in self.scan()[0]], [1, 5])

    def test_unapproved_answers_and_answers_with_no_asker_never_count(self):
        f.recognition(make_user(), BASE, "helpful_answer")
        row = f.recognition(make_user(), BASE, "helpful_answer", status="pending")
        f.receipt(make_user(), BASE, origin="relay", kind="helpful", recognition=row)
        self.assertEqual(self.scan()[0], [])

    def test_a_reversed_answer_revokes_the_tier(self):
        from community_chat.volunteer.models import VolunteerRecognition

        member = make_user()
        row = answer(member, BASE)
        live_engine(self.rule)
        VolunteerRecognition.objects.filter(pk=row.pk).update(status="reversed")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("community.answer", member, 1).metadata["revoked_reason"], "reversed")
