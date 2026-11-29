"""Rule ``community.roo_wardrobe_spend`` (``roo.wardrobe``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def outfit(user, at, **fields):
    values = dict(reference_type="ROO_WARDROBE", kind="SPEND")
    values.update(fields)
    return f.ledger(user, at, **values)


@override_settings(**SETTINGS)
class WardrobeSpendRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.roo_wardrobe_spend"]
    query_budget = 6

    def create(self, user, at):
        return outfit(user, at).pk

    def test_exclusions(self):
        outfit(make_user(), BASE, kind="EARN")
        outfit(make_user(), BASE, reference_type="CONTENT_FACTORY_IMAGE")
        self.assertEqual(self.scan()[0], [])

    def test_a_refund_revokes(self):
        member = make_user()
        row = outfit(member, BASE)
        live_engine(self.rule)
        f.ledger(member, BASE + timedelta(days=1), kind="REFUND", refund_of=row)
        f.reverse(self.rule)
        self.assertEqual(f.held_row("roo.wardrobe", member).metadata["revoked_reason"], "refunded")
