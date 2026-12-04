"""Rule ``community.roo_purchased`` (``roo.topup``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class RooPurchasedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.roo_purchased"]
    query_budget = 10

    def create(self, user, at):
        return f"roo.pointspurchase:{f.points_purchase(user, at).pk}"

    def test_a_production_app_store_purchase_counts(self):
        member = make_user()
        row = f.apple_purchase(member, BASE)
        self.assertEqual([hit.evidence_ref for hit in self.scan()[0]], [f"roo.appleiaptransaction:{row.pk}"])

    def test_exclusions(self):
        f.apple_purchase(make_user(), BASE, environment="Sandbox")
        f.apple_purchase(make_user(), BASE, revoked_at=BASE + timedelta(days=1))
        f.apple_purchase(make_user(), BASE, granted=False)
        f.points_purchase(make_user(), BASE, status="pending")
        self.assertEqual(self.scan()[0], [])

    def test_a_refund_revokes(self):
        from roo.models import PointsPurchase

        member = make_user()
        self.create(member, BASE)
        live_engine(self.rule)
        PointsPurchase.objects.filter(user=member).update(status="refunded")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("roo.topup", member).metadata["revoked_reason"], "refunded")
