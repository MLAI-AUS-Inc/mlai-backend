"""Rule ``founder.finance_connected`` (``pulse.numbers``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, live_engine, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class FinanceConnectedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.finance_connected"]
    query_budget = 6

    def create(self, user, at):
        return f.external(user, at, "stripe").pk

    def test_xero_and_bank_feeds_count_other_providers_and_errors_never_do(self):
        xero, bank = make_user(), make_user()
        f.external(xero, BASE, "xero", status="syncing")
        f.external(bank, BASE + timedelta(minutes=1), "bank_feed")
        f.external(make_user(), BASE, "notion")
        f.external(make_user(), BASE, "stripe", status="error")
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [xero.pk, bank.pk])

    def test_disconnected_within_seven_days_revokes_but_later_keeps(self):
        from integrations.models import ExternalServiceConnection

        quick, late = make_user(), make_user()
        first = f.external(quick, BASE, "stripe")
        second = f.external(late, BASE + timedelta(minutes=1), "xero")
        live_engine(self.rule)
        ExternalServiceConnection.objects.filter(pk=first.pk).update(status="disconnected",
                                                                     updated_at=BASE + timedelta(days=1))
        ExternalServiceConnection.objects.filter(pk=second.pk).update(status="disconnected",
                                                                      updated_at=BASE + timedelta(days=9))
        f.reverse(self.rule)
        self.assertEqual(f.held_row("pulse.numbers", quick).metadata["revoked_reason"], "disconnected")
        self.assertEqual(f.held_row("pulse.numbers", late).status, "awarded")
