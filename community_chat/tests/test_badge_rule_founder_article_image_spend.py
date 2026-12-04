"""Rule ``founder.article_image_spend`` (``articles.image``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, live_engine, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


def spend(user, at, **fields):
    values = dict(reference_type="CONTENT_FACTORY_IMAGE", kind="SPEND")
    values.update(fields)
    return f.ledger(user, at, **values)


@override_settings(**SETTINGS)
class ArticleImageSpendRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.article_image_spend"]
    query_budget = 6

    def create(self, user, at):
        return spend(user, at).pk

    def test_exclusions(self):
        spend(make_user(), BASE, kind="EARN")
        spend(make_user(), BASE, reference_type="ROO_WARDROBE")
        member = make_user()
        f.ledger(member, BASE + timedelta(days=1), kind="REFUND", refund_of=spend(member, BASE))
        self.assertEqual(self.scan()[0], [])

    def test_a_refund_revokes(self):
        member = make_user()
        row = spend(member, BASE)
        live_engine(self.rule)
        f.ledger(member, BASE + timedelta(days=1), kind="REFUND", refund_of=row)
        f.reverse(self.rule)
        self.assertEqual(f.held_row("articles.image", member).metadata["revoked_reason"], "refunded")
