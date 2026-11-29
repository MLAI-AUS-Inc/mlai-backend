"""Rule ``founder.security_check_repeat`` (``security.again``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, live_engine, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class SecurityCheckRepeatRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.security_check_repeat"]
    scan_from = BASE - timedelta(days=1)
    query_budget = 6

    def create(self, user, at):
        f.checkout(user, at - timedelta(days=40))
        return f.checkout(user, at).pk

    def test_a_second_check_within_thirty_days_never_counts(self):
        # A second check for the same audit cannot exist (``audit_id`` is unique), so the
        # rule's different-audit condition is a guard only.
        soon = make_user()
        f.checkout(soon, BASE - timedelta(days=20))
        f.checkout(soon, BASE)
        self.assertEqual(self.scan()[0], [])

    def test_test_mode_and_refunded_checks_never_count(self):
        member = make_user()
        f.checkout(member, BASE - timedelta(days=40))
        f.checkout(member, BASE, test_mode=True)
        f.checkout(member, BASE + timedelta(minutes=1), status="refunded")
        self.assertEqual(self.scan()[0], [])

    def test_a_refund_revokes(self):
        from roo.cybertest_models import CybertestCheckout

        member = make_user()
        pk = self.create(member, BASE)
        live_engine(self.rule)
        CybertestCheckout.objects.filter(pk=pk).update(status="refunded")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("security.again", member).metadata["revoked_reason"], "refunded")
