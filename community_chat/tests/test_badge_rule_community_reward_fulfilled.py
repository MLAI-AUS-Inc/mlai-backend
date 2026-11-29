"""Rule ``community.reward_fulfilled`` (``roo.reward``)."""


from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class RewardFulfilledRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.reward_fulfilled"]
    query_budget = 6

    def create(self, user, at):
        return f.reward_redemption(user, at).pk

    def test_unfulfilled_redemptions_never_count(self):
        f.reward_redemption(make_user(), BASE, status="requested")
        f.reward_redemption(make_user(), BASE, status="cancelled")
        self.assertEqual(self.scan()[0], [])
