"""Rule ``community.merch_fulfilled`` (``merch.first``)."""


from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MerchFulfilledRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.merch_fulfilled"]
    query_budget = 6

    def create(self, user, at):
        return f.recognition(user, at, "buy_merch").pk

    def test_unapproved_merch_never_counts(self):
        f.recognition(make_user(), BASE, "buy_merch", status="pending")
        self.assertEqual(self.scan()[0], [])

    def test_a_reversed_order_revokes(self):
        from community_chat.volunteer.models import VolunteerRecognition

        member = make_user()
        pk = self.create(member, BASE)
        live_engine(self.rule)
        VolunteerRecognition.objects.filter(pk=pk).update(status="reversed")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("merch.first", member).metadata["revoked_reason"], "reversed")
