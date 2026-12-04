"""Rule ``founder.website_github_connected`` (``articles.connect``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, live_engine, make_user, organisation,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class WebsiteGithubConnectedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.website_github_connected"]
    query_budget = 6

    def create(self, user, at):
        return f.website_connection(user, at).pk

    def test_exclusions(self):
        f.website_connection(make_user(), BASE, disconnected_at=BASE + timedelta(days=2))
        org = organisation()
        f.website_connection(make_user(), BASE, org=org)
        with self.settings(FOUNDER_TEST_ORGANIZATION_IDS=str(org.pk)):
            self.assertEqual(self.scan()[0], [])

    def test_disconnected_within_seven_days_revokes_unless_another_connection_is_left(self):
        from content_factory.website_models import WebsiteConnection

        alone, backed = make_user(), make_user()
        first = f.website_connection(alone, BASE)
        second = f.website_connection(backed, BASE + timedelta(minutes=1))
        live_engine(self.rule)
        f.website_connection(backed, BASE + timedelta(days=1))
        WebsiteConnection.objects.filter(pk__in=[first.pk, second.pk]).update(disconnected_at=BASE + timedelta(days=2))
        f.reverse(self.rule)
        self.assertEqual(f.held_row("articles.connect", alone).metadata["revoked_reason"], "disconnected")
        self.assertEqual(f.held_row("articles.connect", backed).status, "awarded")
