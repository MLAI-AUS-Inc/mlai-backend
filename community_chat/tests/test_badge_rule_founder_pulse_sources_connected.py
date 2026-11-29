"""Rule ``founder.pulse_sources_connected`` (``pulse.sources, tiers 3 and 6``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, live_engine, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class PulseSourcesConnectedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.pulse_sources_connected"]
    expected_tier = 3
    scan_from = BASE - timedelta(days=1)
    query_budget = 10

    def create(self, user, at):
        f.external(user, at - timedelta(days=10), "notion")
        f.external(user, at - timedelta(days=9), "slack")
        return f"integrations.externalserviceconnection:{f.external(user, at, 'linear').pk}"

    def test_google_counts_once_with_google_drive(self):
        member = make_user()
        f.external(member, BASE - timedelta(days=10), "notion")
        f.external(member, BASE - timedelta(days=9), "google_drive")
        f.google(member, BASE)
        self.assertEqual(self.scan()[0], [])
        other = make_user()
        f.external(other, BASE - timedelta(days=10), "notion")
        f.external(other, BASE - timedelta(days=9), "slack")
        row = f.google(other, BASE + timedelta(minutes=1))
        self.assertEqual([hit.evidence_ref for hit in self.scan()[0]], [f"integrations.googleconnection:{row.pk}"])

    def test_a_source_disconnected_within_seven_days_never_counts(self):
        member = make_user()
        f.external(member, BASE - timedelta(days=10), "notion")
        f.external(member, BASE - timedelta(days=9), "slack", status="disconnected",
                   updated_at=BASE - timedelta(days=8))
        f.external(member, BASE, "linear")
        self.assertEqual(self.scan()[0], [])

    def test_a_quick_disconnect_revokes_the_tier(self):
        from integrations.models import ExternalServiceConnection

        member = make_user()
        self.create(member, BASE)
        live_engine(self.rule)
        ExternalServiceConnection.objects.filter(user=member, provider="linear").update(
            status="disconnected", updated_at=BASE + timedelta(days=1))
        f.reverse(self.rule)
        self.assertEqual(f.held_row("pulse.sources", member, 3).status, "revoked")
