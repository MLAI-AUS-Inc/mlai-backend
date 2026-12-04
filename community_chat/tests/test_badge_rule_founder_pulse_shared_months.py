"""Rule ``founder.pulse_shared_months`` (``pulse.streak, tiers 3, 6 and 12``)."""

from datetime import date, timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, company_for, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


def seed(user, org):
    f.approval(user, BASE - timedelta(days=61), org=org, month=date(2026, 7, 1))
    f.approval(user, BASE - timedelta(days=30), org=org, month=date(2026, 8, 1))


@override_settings(**SETTINGS)
class PulseSharedMonthsRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.pulse_shared_months"]
    expected_tier = 3
    scan_from = BASE - timedelta(days=1)
    query_budget = 10

    def create(self, user, at):
        org = company_for(user).organization
        seed(user, org)
        return f.approval(user, at, org=org, month=date(2026, 9, 1)).pk

    def test_a_month_approved_more_than_45_days_after_its_end_never_counts(self):
        member = make_user()
        org = company_for(member).organization
        seed(member, org)
        f.approval(member, BASE, org=org, month=date(2026, 6, 1))
        self.assertEqual(self.scan()[0], [])

    def test_the_same_month_twice_and_just_me_updates_count_once_or_never(self):
        member = make_user()
        org = company_for(member).organization
        seed(member, org)
        f.approval(member, BASE, org=org, month=date(2026, 8, 1))
        f.approval(member, BASE + timedelta(minutes=1), org=org, month=date(2026, 9, 1), audience=("just_me",))
        self.assertEqual(self.scan()[0], [])

    def test_teammates_count_the_startups_months_while_they_were_on_the_team(self):
        owner, teammate = make_user(), make_user()
        company = f.shared_company(owner)
        f.membership(company, teammate, BASE - timedelta(days=100))
        seed(owner, company.organization)
        f.approval(owner, BASE, org=company.organization, month=date(2026, 9, 1))
        self.assertEqual(sorted(hit.user_id for hit in self.scan()[0]), sorted([owner.pk, teammate.pk]))
