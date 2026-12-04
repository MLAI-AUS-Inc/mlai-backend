"""Rule ``community.chat_days`` (``community.regular, tiers 10, 50 and 100``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def post(user, at, **fields):
    row = f.receipt(user, at, origin="relay", kind="post", **fields)
    return f.stamp(row, source={"channel_id": "public-tests", "source_id": str(row.pk)})


def seed(user, at, days=9):
    for day in range(1, days + 1):
        post(user, at - timedelta(days=day * 2))


@override_settings(**SETTINGS, MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID="TSYNTH",
                   COMMUNITY_CHAT_VOLUNTEER_CHANNELS={"general": "public-tests"})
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
        link = f.identity_link(member, BASE - timedelta(days=60), slack_user_id="UHUMAN001")
        for day in range(1, 10):
            f.slack_message(link.slack_user_id, BASE - timedelta(days=day * 2))
        row = f.slack_message(link.slack_user_id, BASE)
        f.slack_message("UNLINKED", BASE)
        self.assertEqual([hit.evidence_ref for hit in self.scan()[0]],
                         [f"integrations.communitybridgemessagelink:{row.pk}"])

    def test_bot_ineligible_and_deleted_messages_never_count(self):
        member = make_user()
        link = f.identity_link(member, BASE - timedelta(days=60), slack_user_id="UHUMAN001")
        seed(member, BASE)
        f.slack_message(link.slack_user_id, BASE, payload={"event": {"subtype": "bot_message"}})
        f.slack_message(link.slack_user_id, BASE, payload={"event": {"bot_id": "B1"}})
        deleted = f.slack_message(link.slack_user_id, BASE)
        f.stamp(deleted, source_deleted_at=BASE)
        post(member, BASE, status="ineligible")
        self.assertEqual(self.scan()[0], [])

    def test_private_members_only_other_workspace_and_unverified_authorship_never_count(self):
        from integrations.models import CommunityBridgeChannel, CommunityBridgeReceipt

        member = make_user()
        link = f.identity_link(member, BASE - timedelta(days=60), slack_user_id="UHUMAN001")
        seed(member, BASE)
        for workspace, visibility, audience, channel_id in (
            ("TSYNTH", "private", "community", "CPRIVATE"),
            ("TSYNTH", "public", "members", "CMEMBERS"),
            ("TOTHER", "public", "community", "COTHER"),
            ("TSYNTH", "public", "community", "DPRIVATE"),
        ):
            channel = CommunityBridgeChannel.objects.create(slack_workspace_id=workspace, slack_channel_id=channel_id,
                                                            slack_visibility=visibility, audience=audience)
            f.slack_message(link.slack_user_id, BASE, channel=channel)
        self.assertEqual(self.scan()[0], [])
        public = f.slack_message(link.slack_user_id, BASE)
        CommunityBridgeReceipt.objects.filter(channel=public.channel).delete()
        self.assertEqual(self.scan()[0], [])
        f.stamp(link, slack_workspace_id="TOTHER")
        f.slack_message(link.slack_user_id, BASE + timedelta(minutes=5))
        self.assertEqual(self.scan()[0], [])
        with self.settings(MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID=""):
            self.assertEqual(self.scan()[0], [])

    def test_delayed_delivery_notices_new_qualifying_days_with_real_occurrence_dates(self):
        member = make_user()
        link = f.identity_link(member, BASE - timedelta(days=60), slack_user_id="UHUMAN001")
        for day in range(12, 2, -1):
            f.slack_message(link.slack_user_id, BASE - timedelta(days=day), captured_at=BASE)
        hits = self.scan()[0]
        self.assertEqual([(hit.user_id, hit.tier, hit.became_true_at.date()) for hit in hits],
                         [(member.pk, 10, (BASE - timedelta(days=3)).date())])
        self.assertLess(hits[0].became_true_at, BASE)

    def test_legacy_proof_matches_the_specific_internal_public_message(self):
        from integrations.models import CommunityBridgeReceipt

        member = make_user()
        link = f.identity_link(member, BASE - timedelta(days=60), slack_user_id="UHUMAN001")
        f.slack_message(link.slack_user_id, BASE - timedelta(days=1))
        seed(member, BASE, days=8)
        missing = f.slack_message(link.slack_user_id, BASE)
        CommunityBridgeReceipt.objects.filter(source_message_id=missing.source_message_id).delete()
        f.slack_message(link.slack_user_id, BASE, payload={"is_ext_shared_channel": True})
        f.slack_message(link.slack_user_id, BASE, payload={"event": {"channel_type": "group"}})
        f.slack_message(link.slack_user_id, BASE, payload={"event": {"ts": "1234567890.123456"}})
        self.assertEqual(self.scan()[0], [])
        real = f.slack_message(link.slack_user_id, BASE)
        self.assertEqual([hit.evidence_ref for hit in self.scan()[0]],
                         [f"integrations.communitybridgemessagelink:{real.pk}"])

    def test_relay_unknown_room_deletion_and_service_actor_are_excluded(self):
        member = make_user()
        seed(member, BASE)
        unknown = post(member, BASE)
        f.stamp(unknown, source={"channel_id": "private", "source_id": "hidden"})
        deleted = post(member, BASE)
        invalidation = f.receipt(member, BASE, origin="relay", kind="invalidation", metadata={"deletion_kind": 9005})
        f.stamp(invalidation, source={"channel_id": "public-tests", "source_id": str(deleted.pk)})
        post(member, BASE, metadata={"service_account": True})
        self.assertEqual(self.scan()[0], [])

    @override_settings(COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TSYNTH")
    def test_linked_slack_and_native_accounts_have_one_activity_calendar(self):
        from core.models import SlackFounderAccountLink
        from community_chat.volunteer.badges.rules.base import local_date

        alias, founder = make_user(slack_id="UHUMAN001"), make_user()
        f.stamp(alias, email="uhuman001@slack.placeholder.com")
        binding = f.identity_link(founder, BASE - timedelta(days=60), slack_user_id=alias.slack_id)
        for day in range(5):
            post(alias, BASE - timedelta(days=day + 5))
        for day in range(5):
            f.slack_message(alias.slack_id, BASE - timedelta(days=day))
        self.assertEqual(self.scan()[0], [])
        association = SlackFounderAccountLink.objects.create(slack_user=alias, founder_user=founder, verified_at=BASE)
        hits = self.scan()[0]
        self.assertEqual([(hit.user_id, hit.tier, local_date(hit.became_true_at)) for hit in hits],
                         [(founder.pk, 10, local_date(BASE))])
        evidence = [(founder.pk, "community.regular", 10, hits[0].evidence_ref, local_date(BASE))]
        self.assertFalse(self.rule.stale_qualifications(evidence))
        f.stamp(alias, is_staff=True)
        self.assertEqual(self.scan()[0], [])
        self.assertTrue(self.rule.stale_qualifications(evidence))
        f.stamp(alias, is_staff=False)
        f.stamp(binding, user=make_user())
        self.assertEqual(self.scan()[0], [])
        association.delete()
        self.assertTrue(self.rule.stale_qualifications(evidence))
