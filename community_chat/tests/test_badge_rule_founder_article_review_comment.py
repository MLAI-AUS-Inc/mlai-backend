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
