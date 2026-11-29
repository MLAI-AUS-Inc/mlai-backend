"""Rule ``founder.first_live_article`` (``articles.page``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, company_for, make_user, organisation
from community_chat.volunteer.badges.rules import REGISTRY


def article(org, at, slug=None):
    from content_factory.models import WrittenArticle

    slug = slug or f"post-{org.pk}-{int(at.timestamp())}"
    return WrittenArticle.objects.create(organization=org, title=slug, slug=slug, category="guides",
                                         primary_keyword=slug, live_verified_at=at)


@override_settings(**SETTINGS)
class FirstLiveArticleRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.first_live_article"]
    query_budget = 10

    def create(self, user, at):
        org = organisation()
        company_for(user, org=org)
        return article(org, at).pk

    def test_only_the_organisations_first_live_article_counts(self):
        member = make_user()
        org = organisation()
        company_for(member, org=org)
        article(org, BASE)
        article(org, BASE + timedelta(days=1))
        hits, _, _ = self.scan()
        self.assertEqual([(hit.user_id, hit.became_true_at) for hit in hits], [(member.pk, BASE)])
        self.assertEqual(self.scan(after=(BASE + timedelta(hours=1), None))[0], [])

    def test_unverified_articles_never_count(self):
        from content_factory.models import WrittenArticle

        org = organisation()
        company_for(make_user(), org=org)
        WrittenArticle.objects.create(organization=org, title="Draft", slug="draft", category="guides",
                                      primary_keyword="draft")
        self.assertEqual(self.scan()[0], [])

    def test_shared_startup_goes_to_members_active_at_that_moment(self):
        from founder_tools.models import StartupMembership, VibeRaisingCompany

        org = organisation()
        founder, early, late, gone = (make_user() for _ in range(4))
        company = company_for(founder, org=org, membership_policy=VibeRaisingCompany.SHARED_ACCESS)
        for person, joined, removed in ((founder, BASE - timedelta(days=9), None),
                                        (early, BASE - timedelta(days=1), None),
                                        (late, BASE + timedelta(days=1), None),
                                        (gone, BASE - timedelta(days=5), BASE - timedelta(days=2))):
            StartupMembership.objects.create(company=company, user=person, joined_at=joined, removed_at=removed,
                                             source="invite")
        article(org, BASE)
        hits, _, _ = self.scan()
        self.assertEqual(sorted(hit.user_id for hit in hits), sorted([founder.pk, early.pk]))

    def test_a_member_of_two_startups_earns_it_once_per_page(self):
        member = make_user()
        for offset in (0, 1):
            org = organisation()
            company_for(member, org=org)
            article(org, BASE + timedelta(minutes=offset))
        self.assertEqual(len(self.scan()[0]), 1)

    def test_test_organisations_are_excluded(self):
        org = organisation()
        company_for(make_user(), org=org)
        article(org, BASE)
        with self.settings(FOUNDER_TEST_ORGANIZATION_IDS=str(org.pk)):
            self.assertEqual(self.scan()[0], [])

    def test_rejoined_members_earn_during_prior_tenure_but_not_in_the_gap(self):
        from community_chat.tests import badge_rule_factories as f

        owner, returning = make_user(), make_user()
        for day, expected in ((-9, True), (-5, False), (0, True)):
            company = f.shared_company(owner)
            f.membership(company, returning, BASE - timedelta(days=2))
            for offset, kind in ((-10, "joined"), (-7, "removed"), (-2, "rejoined")):
                f.membership_event(company, owner, returning, BASE + timedelta(days=offset), kind=kind)
            row = article(company.organization, BASE + timedelta(days=day))
            hits = self.scan()[0]
            self.assertEqual(any(hit.user_id == returning.pk and hit.evidence_ref.endswith(str(row.pk))
                                 for hit in hits), expected)
            # Scope the next iteration to its own first article.
            row.delete()

    def test_all_legacy_companies_and_all_shared_members_are_accounted_for(self):
        from django.contrib.auth import get_user_model
        from founder_tools.models import StartupMembership
        from community_chat.tests import badge_rule_factories as f
        from community_chat.volunteer.badges.rules.founder import startup_people

        org = organisation()
        owners = [make_user() for _ in range(21)]
        for owner in owners:
            company_for(owner, org=org)
        shared = f.shared_company(owners[0])
        members = get_user_model().objects.bulk_create(
            [get_user_model()(email=f"synthetic-long-roster-{i}@example.test") for i in range(201)])
        StartupMembership.objects.bulk_create([
            StartupMembership(company=shared, user=user, joined_at=BASE - timedelta(days=1), source="invite")
            for user in members
        ])
        self.assertEqual(startup_people([(org.pk, BASE)])[(org.pk, BASE)], {user.pk for user in owners})
        self.assertEqual(startup_people([(shared.organization_id, BASE)])[(shared.organization_id, BASE)],
                         {user.pk for user in members} | {owners[0].pk})
