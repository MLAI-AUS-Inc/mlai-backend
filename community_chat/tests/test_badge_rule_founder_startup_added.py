"""Rule ``founder.startup_added`` (``startup.add``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, company_for, make_user, organisation
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class StartupAddedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.startup_added"]

    def create(self, user, at, **fields):
        from founder_tools.models import VibeRaisingCompany

        company = company_for(user, **fields)
        VibeRaisingCompany.objects.filter(pk=company.pk).update(created_at=at)
        return company.pk

    def test_only_the_first_startup_counts(self):
        member = make_user()
        self.create(member, BASE)
        self.create(member, BASE + timedelta(days=2))
        hits, _, _ = self.scan()
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].became_true_at, BASE)
        # A later startup seen on its own page is still not a "first".
        self.assertEqual(self.scan(after=(BASE + timedelta(days=1), None))[0], [])

    def test_closed_and_ownerless_startups_never_count(self):
        from django.utils import timezone

        self.create(make_user(), BASE, closed_at=timezone.now())
        from founder_tools.models import VibeRaisingCompany

        VibeRaisingCompany.objects.create(name="No owner", organization=organisation())
        self.assertEqual(self.scan()[0], [])

    def test_test_organisations_are_excluded(self):
        org = organisation()
        self.create(make_user(), BASE, org=org)
        with self.settings(FOUNDER_TEST_ORGANIZATION_IDS=str(org.pk)):
            self.assertEqual(self.scan()[0], [])
        self.assertEqual(len(self.scan()[0]), 1)

    def test_staff_and_placeholder_accounts_are_dropped_by_the_engine(self):
        from community_chat.tests.badge_rule_support import badge_rows, live_engine

        staff = make_user(is_staff=True)
        self.create(staff, BASE)
        from django.contrib.auth import get_user_model

        placeholder = get_user_model().objects.create_user(email="lazy@slack.placeholder.com")
        self.create(placeholder, BASE + timedelta(minutes=1))
        tally = live_engine(self.rule)
        self.assertEqual(dict(tally.ineligible), {"placeholder": 1, "staff": 1})
        self.assertFalse(badge_rows("startup.add").exists())
