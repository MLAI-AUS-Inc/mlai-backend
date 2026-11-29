"""Rule ``community.arcade_top_prize`` (``arcade.jackpot``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def round_(user, at, status="revealed", prize="codex_credits"):
    return f.receipt(user, at - timedelta(minutes=5), origin="mlai_arcade", kind="round", status=status,
                     metadata={"prize": prize}, updated_at=at)


@override_settings(**SETTINGS)
class ArcadeTopPrizeRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.arcade_top_prize"]
    query_budget = 6

    def create(self, user, at):
        return round_(user, at).pk

    def test_event_tickets_count_and_small_prizes_never_do(self):
        ticket = make_user()
        round_(ticket, BASE, prize="event_ticket")
        round_(make_user(), BASE + timedelta(minutes=1), prize="roo_points")
        round_(make_user(), BASE + timedelta(minutes=2), status="pending")
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [ticket.pk])
