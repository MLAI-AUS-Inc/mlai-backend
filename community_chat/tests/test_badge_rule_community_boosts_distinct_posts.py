"""Rule ``community.boosts_distinct_posts`` (``community.boost, tiers 3, 10 and 50``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def boost(user, at, post=None):
    return f.recognition(user, at, "boost_startup", outcome=post or f"boost:{user.pk}:{at.timestamp()}")


def link_love(user, at, number=1, **fields):
    values = dict(kind="EARN", source="EVENT", delta_microroo=2_000_000, description="link-love",
                  idempotency_key=f"link_love:C0SYNTH:{int(at.timestamp())}.{number:06d}:U{user.pk}")
    values.update(fields)
    return f.ledger(user, at, **values)


@override_settings(**SETTINGS, ROO_LINK_LOVE_SLACK_CHANNEL_ID="C0SYNTH")
class BoostedPostsRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.boosts_distinct_posts"]
    expected_tier = 3
    scan_from = BASE - timedelta(days=1)
    query_budget = 10

    def create(self, user, at):
        boost(user, at - timedelta(days=5))
        boost(user, at - timedelta(days=4))
        return f"volunteer.recognition:{boost(user, at).pk}"

    def test_slack_link_love_counts_and_reactions_never_do(self):
        member = make_user()
        boost(member, BASE - timedelta(days=5))
        link_love(member, BASE - timedelta(days=4))
        link_love(member, BASE - timedelta(days=3), description="reaction")
        row = link_love(member, BASE, number=2)
        self.assertEqual([hit.evidence_ref for hit in self.scan()[0]], [f"roo.ledger:{row.pk}"])

    def test_one_post_boosted_by_two_members_counts_for_each(self):
        first, second = make_user(), make_user()
        for member in (first, second):
            boost(member, BASE - timedelta(days=5))
            boost(member, BASE - timedelta(days=4))
            boost(member, BASE, post="post-shared")
        self.assertEqual(sorted(hit.user_id for hit in self.scan()[0]), sorted([first.pk, second.pk]))

    def test_an_undone_boost_revokes_the_tier(self):
        from community_chat.volunteer.models import VolunteerRecognition

        member = make_user()
        self.create(member, BASE)
        live_engine(self.rule)
        VolunteerRecognition.objects.filter(user=member).order_by("occurred_at").filter(
            occurred_at__lt=BASE).update(status="reversed")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("community.boost", member, 3).metadata["revoked_reason"], "boost_undone")

    @override_settings(COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TBOOST")
    def test_slack_recipient_aliases_and_the_native_mirror_are_one_distinct_post(self):
        from integrations.models import CommunityBridgeChannel, CommunityBridgeMessageLink

        member = make_user()
        at = BASE - timedelta(hours=3)
        ts = "1790000000.012345"
        prefix = f"link_love:C0SYNTH:{ts}"
        link_love(member, at, idempotency_key=f"{prefix}:U{member.pk}")
        link_love(member, at + timedelta(minutes=1), idempotency_key=f"{prefix}:profile:{member.community_chat_profile_id}")
        mapping = CommunityBridgeChannel.objects.create(
            slack_workspace_id="TBOOST", slack_channel_id="C0SYNTH", audience="community", slack_visibility="public",
        )
        root = "e" * 64
        CommunityBridgeMessageLink.objects.create(
            channel=mapping, source_platform="slack", source_channel_id="C0SYNTH", source_message_id=ts,
            destination_platform="buzz", destination_channel_id="synthetic", destination_message_id=root,
        )
        native = boost(member, at + timedelta(minutes=2))
        type(native).objects.filter(pk=native.pk).update(source={"source_id": root})
        link_love(member, BASE - timedelta(hours=1), number=2)
        self.assertEqual(self.scan()[0], [])
        third = boost(member, BASE)
        self.assertEqual([(hit.user_id, hit.tier, hit.evidence_ref) for hit in self.scan()[0]],
                         [(member.pk, 3, f"volunteer.recognition:{third.pk}")])
