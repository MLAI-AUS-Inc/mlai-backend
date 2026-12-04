"""Rule ``community.app_installed`` (``app.installed``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class AppInstalledRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.app_installed"]
    query_budget = 6

    def create(self, user, at):
        return f.device(user, at).pk

    def test_web_unverified_and_quickly_revoked_devices_never_count(self):
        f.device(make_user(), BASE, platform="web")
        f.device(make_user(), BASE, platform="")
        f.device(make_user(), BASE, status="pending")
        f.device(make_user(), BASE, status="revoked", revoked_at=BASE + timedelta(days=2))
        self.assertEqual(self.scan()[0], [])

    def test_a_device_revoked_after_a_week_still_counts(self):
        member = make_user()
        f.device(member, BASE, status="revoked", revoked_at=BASE + timedelta(days=8))
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [member.pk])

    def test_revoked_within_seven_days_reverses(self):
        from community_chat.models import CommunityChatDevice

        member = make_user()
        pk = self.create(member, BASE)
        live_engine(self.rule)
        CommunityChatDevice.objects.filter(pk=pk).update(status="revoked", revoked_at=BASE + timedelta(days=1))
        f.reverse(self.rule)
        self.assertEqual(f.held_row("app.installed", member).metadata["revoked_reason"], "device_revoked")
