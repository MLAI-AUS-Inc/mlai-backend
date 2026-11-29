"""Rule ``community.arcade_round_revealed`` (``arcade.spin``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def round_(user, at, status="revealed", prize="roo_points"):
    return f.receipt(user, at - timedelta(minutes=5), origin="mlai_arcade", kind="round", status=status,
                     metadata={"prize": prize}, updated_at=at)


@override_settings(**SETTINGS)
class ArcadeRoundRevealedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.arcade_round_revealed"]
    query_budget = 6

    def create(self, user, at):
        return round_(user, at).pk

    def test_unrevealed_rounds_never_count(self):
        round_(make_user(), BASE, status="pending")
        self.assertEqual(self.scan()[0], [])
