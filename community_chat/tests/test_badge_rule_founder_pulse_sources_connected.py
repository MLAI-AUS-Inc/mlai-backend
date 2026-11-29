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
        return f.interval(f.external(user, at, "linear")).pk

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
        self.assertEqual([hit.evidence_ref for hit in self.scan()[0]], [f"integrations.badgeconnectioninterval:{f.interval(row).pk}"])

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
        from django.utils import timezone

        row = ExternalServiceConnection.objects.get(user=member, provider="linear")
        f.stamp(f.interval(row), started_at=timezone.now() - timedelta(days=1))
        ExternalServiceConnection.objects.filter(pk=row.pk).update(status="disconnected")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("pulse.sources", member, 3).status, "revoked")

    def test_google_deletion_keeps_a_settled_source_and_drops_a_short_one(self):
        from django.utils import timezone

        now = timezone.now()
        for days, qualifies in ((6, False), (8, True)):
            member = make_user()
            f.external(member, BASE, "slack")
            f.external(member, BASE, "notion")
            google = f.google(member, now - timedelta(days=days))
            captured = f.interval(google)
            google.delete()
            captured.refresh_from_db()
            self.assertIsNotNone(captured.ended_at)
            self.assertEqual(self.rule.recount({member.pk})[member.pk] >= 3, qualifies)
