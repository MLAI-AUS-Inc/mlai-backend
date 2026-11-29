"""Rule ``community.chat_days`` (``community.regular, tiers 10, 50 and 100``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def post(user, at, **fields):
    return f.receipt(user, at, origin="relay", kind="post", **fields)


def seed(user, at, days=9):
    for day in range(1, days + 1):
        post(user, at - timedelta(days=day * 2))


@override_settings(**SETTINGS)
class ChatDaysRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.chat_days"]
    expected_tier = 10
    scan_from = BASE - timedelta(hours=12)
    query_budget = 12

    def create(self, user, at):
        seed(user, at)
        return f"volunteer.sourcereceipt:{post(user, at).pk}"

    def test_two_messages_on_one_day_are_one_day(self):
        member = make_user()
        seed(member, BASE, days=8)
        post(member, BASE - timedelta(minutes=5))
        post(member, BASE)
        self.assertEqual(self.scan()[0], [])

    def test_slack_messages_count_through_a_verified_link(self):
        member = make_user()
        link = f.identity_link(member, BASE - timedelta(days=60))
        for day in range(1, 10):
            f.slack_message(link.slack_user_id, BASE - timedelta(days=day * 2))
        row = f.slack_message(link.slack_user_id, BASE)
        f.slack_message("UNLINKED", BASE)
        self.assertEqual([hit.evidence_ref for hit in self.scan()[0]],
                         [f"integrations.communitybridgemessagelink:{row.pk}"])

    def test_bot_ineligible_and_deleted_messages_never_count(self):
        member = make_user()
        link = f.identity_link(member, BASE - timedelta(days=60))
        seed(member, BASE)
        f.slack_message(link.slack_user_id, BASE, payload={"event": {"subtype": "bot_message"}})
        f.slack_message(link.slack_user_id, BASE, payload={"event": {"bot_id": "B1"}})
        deleted = f.slack_message(link.slack_user_id, BASE)
        f.stamp(deleted, source_deleted_at=BASE)
        post(member, BASE, status="ineligible")
        self.assertEqual(self.scan()[0], [])
