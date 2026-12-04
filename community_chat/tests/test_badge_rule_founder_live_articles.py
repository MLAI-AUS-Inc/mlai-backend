"""Rule ``founder.live_articles`` (``articles.many, tiers 5, 10 and 25``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, company_for, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


def seed(org, at, count=4):
    for index in range(count):
        f.article(org, at - timedelta(days=10 + index))


@override_settings(**SETTINGS)
class LiveArticlesRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.live_articles"]
    expected_tier = 5
    scan_from = BASE - timedelta(days=1)
    query_budget = 10

    def create(self, user, at):
        org = company_for(user).organization
        seed(org, at)
        return f.article(org, at).pk

    def test_articles_before_a_member_joined_never_count(self):
        owner, newcomer = make_user(), make_user()
        company = f.shared_company(owner)
        seed(company.organization, BASE)
        f.membership(company, newcomer, BASE - timedelta(days=1))
        f.article(company.organization, BASE)
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [owner.pk])

    def test_each_startup_is_counted_on_its_own(self):
        member = make_user()
        first, second = company_for(member), company_for(member)
        for index in range(3):
            f.article(first.organization, BASE - timedelta(days=10 + index))
            f.article(second.organization, BASE - timedelta(days=10 + index))
        f.article(first.organization, BASE)
        self.assertEqual(self.scan()[0], [])

    def test_unverified_and_test_organisation_articles_never_count(self):
        from content_factory.models import WrittenArticle

        member = make_user()
        org = company_for(member).organization
        seed(org, BASE)
        row = f.article(org, BASE)
        with self.settings(FOUNDER_TEST_ORGANIZATION_IDS=str(org.pk)):
            self.assertEqual(self.scan()[0], [])
        WrittenArticle.objects.filter(pk=row.pk).update(live_verified_at=None)
        self.assertEqual(self.scan()[0], [])

    def test_counts_only_proven_periods_across_a_rejoin(self):
        owner, returning = make_user(), make_user()
        company = f.shared_company(owner)
        f.membership(company, returning, BASE - timedelta(days=3))
        for offset, kind in ((-12, "joined"), (-7, "removed"), (-3, "rejoined")):
            f.membership_event(company, owner, returning, BASE + timedelta(days=offset), kind=kind)
        for offset in (-11, -10, -8, -6, -5, -4, -2, 0):
            f.article(company.organization, BASE + timedelta(days=offset))
        hits = self.scan()[0]
        self.assertEqual([(hit.user_id, hit.tier, hit.became_true_at) for hit in hits], [(returning.pk, 5, BASE)])

    def test_late_joiner_earns_at_the_exact_threshold_after_more_than_500_old_articles(self):
        from content_factory.models import WrittenArticle

        owner, newcomer = make_user(), make_user()
        company = f.shared_company(owner)
        org = company.organization
        WrittenArticle.objects.bulk_create([
            WrittenArticle(organization=org, title=f"History {n}", slug=f"history-{n}", category="guides",
                           primary_keyword="test", live_verified_at=BASE - timedelta(days=20, minutes=n))
            for n in range(501)
        ])
        f.membership(company, newcomer, BASE - timedelta(days=9))
        for offset in (-8, -7, -6, -5, 0):
            f.article(org, BASE + timedelta(days=offset))
        self.assertEqual([(hit.user_id, hit.tier, hit.became_true_at) for hit in self.scan()[0]],
                         [(newcomer.pk, 5, BASE)])
