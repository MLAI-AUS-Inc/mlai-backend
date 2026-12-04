"""Rule ``founder.startup_abn_verified`` (``startup.abn``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, company_for, make_user, organisation,
)
from community_chat.volunteer.badges.rules import REGISTRY


def verified(user, at, **fields):
    return f.stamp(company_for(user, **fields), abr_verified_at=at)


@override_settings(**SETTINGS)
class StartupAbnVerifiedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.startup_abn_verified"]
    query_budget = 8

    def create(self, user, at):
        return verified(user, at).pk

    def test_unverified_companies_never_count(self):
        company_for(make_user())
        self.assertEqual(self.scan()[0], [])

    def test_shared_startup_goes_to_its_people_at_that_moment(self):
        owner, early, late = make_user(), make_user(), make_user()
        company = f.shared_company(owner)
        f.membership(company, early, BASE - timedelta(days=1))
        f.membership(company, late, BASE + timedelta(days=1))
        f.stamp(company, abr_verified_at=BASE)
        self.assertEqual(sorted(hit.user_id for hit in self.scan()[0]), sorted([owner.pk, early.pk]))

    def test_test_organisations_are_excluded(self):
        org = organisation()
        verified(make_user(), BASE, org=org)
        with self.settings(FOUNDER_TEST_ORGANIZATION_IDS=str(org.pk)):
            self.assertEqual(self.scan()[0], [])
