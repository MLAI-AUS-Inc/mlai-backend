"""Rule ``events.discount_redeemed`` (``roo.event``)."""


from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class DiscountRedeemedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["events.discount_redeemed"]
    query_budget = 6

    def create(self, user, at):
        return f.event_discount(user, at).pk

    def test_unfulfilled_redemptions_never_count(self):
        f.event_discount(make_user(), BASE, status="processing")
        f.event_discount(make_user(), BASE, status="failed")
        self.assertEqual(self.scan()[0], [])

    def test_a_cancelled_redemption_revokes(self):
        from roo.event_discount_models import EventDiscountRedemption

        member = make_user()
        pk = self.create(member, BASE)
        live_engine(self.rule)
        EventDiscountRedemption.objects.filter(pk=pk).update(status="cancelled")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("roo.event", member).metadata["revoked_reason"], "cancelled")
