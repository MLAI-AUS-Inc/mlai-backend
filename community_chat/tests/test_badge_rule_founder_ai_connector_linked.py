"""Rule ``founder.ai_connector_linked`` (``connector.ai``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class AiConnectorLinkedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.ai_connector_linked"]
    query_budget = 6

    def create(self, user, at):
        return f.oauth_binding(user, at).pk

    def test_an_installation_without_a_binding_never_counts(self):
        from agent_runtime.models import AgentInstallation

        AgentInstallation.objects.create(owner=make_user(), name="Synthetic Dot", app_id="openai-dot")
        self.assertEqual(self.scan()[0], [])

    def test_only_the_first_binding_counts(self):
        member = make_user()
        f.oauth_binding(member, BASE)
        f.oauth_binding(member, BASE + timedelta(days=2))
        self.assertEqual(len(self.scan()[0]), 1)
        self.assertEqual(self.scan(after=(BASE + timedelta(days=1), None))[0], [])
