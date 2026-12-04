"""Rule ``community.account_linked`` (``account.linked``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class AccountLinkedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.account_linked"]
    query_budget = 6

    def create(self, user, at):
        return f.identity_link(user, at).pk

    def test_a_link_revoked_within_seven_days_never_counts(self):
        f.identity_link(make_user(), BASE, revoked_at=BASE + timedelta(days=3))
        kept = make_user()
        f.identity_link(kept, BASE + timedelta(minutes=1), revoked_at=BASE + timedelta(days=10))
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [kept.pk])

    def test_revoked_within_seven_days_reverses(self):
        from integrations.models import CommunityBridgeIdentityLink

        member = make_user()
        pk = self.create(member, BASE)
        live_engine(self.rule)
        CommunityBridgeIdentityLink.objects.filter(pk=pk).update(revoked_at=BASE + timedelta(days=1))
        f.reverse(self.rule)
        self.assertEqual(f.held_row("account.linked", member).metadata["revoked_reason"], "disconnected")
