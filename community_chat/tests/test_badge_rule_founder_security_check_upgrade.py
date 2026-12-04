"""Rule ``founder.security_check_upgrade`` (``security.upgrade``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, live_engine, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class SecurityCheckUpgradeRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.security_check_upgrade"]
    query_budget = 6

    def create(self, user, at):
        return f.checkout(user, at, parent_checkout=f.checkout(user, at - timedelta(days=5))).pk

    def test_exclusions(self):
        member = make_user()
        f.checkout(member, BASE, parent_checkout=f.checkout(member, BASE - timedelta(days=5), test_mode=True))
        other = make_user()
        f.checkout(other, BASE, test_mode=True, parent_checkout=f.checkout(other, BASE - timedelta(days=5)))
        third = make_user()
        f.checkout(third, BASE, status="refunded", parent_checkout=f.checkout(third, BASE - timedelta(days=5)))
        f.checkout(make_user(), BASE)                         # a first check is not an upgrade
        self.assertEqual(self.scan()[0], [])

    def test_a_refund_revokes(self):
        from roo.cybertest_models import CybertestCheckout

        member = make_user()
        pk = self.create(member, BASE)
        live_engine(self.rule)
        CybertestCheckout.objects.filter(pk=pk).update(status="refunded")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("security.upgrade", member).status, "revoked")

    def test_parent_must_be_the_same_members_qualifying_delivered_root(self):
        for invalid in ({"test_mode": True}, {"settled_at": None}, {"status": "refunded"},
                        {"delivery_evidence": {"report": {"persisted": False}}}, {"audit_id": None}):
            person = make_user()
            parent = f.checkout(person, BASE - timedelta(days=5), **invalid)
            f.checkout(person, BASE, parent_checkout=parent)
        f.checkout(make_user(), BASE, parent_checkout=f.checkout(make_user(), BASE - timedelta(days=5)))
        self.assertEqual(self.scan()[0], [])

    def test_parent_refund_revokes_a_previously_qualified_upgrade(self):
        from roo.cybertest_models import CybertestCheckout

        member = make_user()
        child_id = self.create(member, BASE)
        live_engine(self.rule)
        parent_id = CybertestCheckout.objects.get(pk=child_id).parent_checkout_id
        CybertestCheckout.objects.filter(pk=parent_id).update(status="refunded")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("security.upgrade", member).status, "revoked")
