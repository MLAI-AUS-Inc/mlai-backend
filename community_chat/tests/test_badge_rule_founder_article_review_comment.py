"""Rule ``founder.article_review_comment`` (``articles.review``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, company_for, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class ArticleReviewCommentRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.article_review_comment"]
    query_budget = 6

    def create(self, user, at):
        return f.review_comment(user, at, company_for(user).organization).pk

    def test_a_team_member_counts_but_an_outsider_never_does(self):
        owner, teammate, outsider = make_user(), make_user(), make_user()
        company = f.shared_company(owner)
        f.membership(company, teammate, BASE - timedelta(days=3))
        f.review_comment(teammate, BASE, company.organization)
        f.review_comment(outsider, BASE + timedelta(minutes=1), company.organization)
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [teammate.pk])

    def test_test_organisations_are_excluded(self):
        member = make_user()
        org = company_for(member).organization
        f.review_comment(member, BASE, org)
        with self.settings(FOUNDER_TEST_ORGANIZATION_IDS=str(org.pk)):
            self.assertEqual(self.scan()[0], [])

    def test_earlier_comments_require_membership_when_written(self):
        owner, returning = make_user(), make_user()
        company = f.shared_company(owner)
        f.membership(company, returning, BASE - timedelta(days=2))
        for offset, kind in ((-12, "joined"), (-7, "removed"), (-2, "rejoined")):
            f.membership_event(company, owner, returning, BASE + timedelta(days=offset), kind=kind)
        f.review_comment(returning, BASE - timedelta(days=15), company.organization)
        qualifying = f.review_comment(returning, BASE - timedelta(days=9), company.organization)
        f.review_comment(returning, BASE - timedelta(days=4), company.organization)
        f.review_comment(returning, BASE, company.organization)
        hits = self.scan()[0]
        self.assertEqual([(hit.user_id, hit.evidence_ref) for hit in hits],
                         [(returning.pk, f"content_factory.vibemarketingcomponentcomment:{qualifying.pk}")])
