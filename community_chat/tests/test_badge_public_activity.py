"""Mixed public providers share canonical member and Melbourne activity days."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, COMMUNITY, SETTINGS, UNTIL, live_engine, make_user
from community_chat.volunteer.badges import relay_facts, slack_facts
from community_chat.volunteer.badges.public_room_scope import BadgePublicRoomScope
from community_chat.volunteer.badges.rules import REGISTRY
from community_chat.volunteer.badges.rules.base import local_date
from roo.models import Ledger


ROOM = "98874cd3-cb25-4d7e-92d7-7e15bebe9e1b"
EPOCH = BASE - timedelta(days=60)


@override_settings(**SETTINGS, COMMUNITY_CHAT_BADGE_SLACK_ENABLED=True,
                   MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID="TEXAMPLE",
                   COMMUNITY_CHAT_BADGE_RELAY_CHANNELS={ROOM: {"public_from": EPOCH.isoformat(), "channel_type": "stream"}})
class MixedPublicBadgeTests(TestCase):
    def setUp(self):
        self.member = make_user()
        self.slack = BadgePublicRoomScope.objects.create(
            community=COMMUNITY, provider="slack", workspace="TEXAMPLE", room_id="CEXAMPLE",
            scope_token="synthetic-slack-epoch", public_from=EPOCH, observed_at=timezone.now(), state={"member": True},
        )

    def native_receipt(self, kind, at, *, qualified=False):
        row = f.receipt(self.member, at, kind=kind, origin=(relay_facts.QUALIFIED if qualified
                                                          else f"{relay_facts.RAW}:{ROOM}"))
        return f.stamp(row, source={"scope_token": relay_facts.scope_token(ROOM, EPOCH.isoformat()),
                                    "epoch": EPOCH.isoformat(), "channel_id": ROOM})

    def slack_receipt(self, kind, at, *, qualified=False, captured=None):
        row = f.receipt(self.member, at, kind=kind, origin=slack_facts.QUALIFIED if qualified else slack_facts.RAW,
                        updated_at=captured or at)
        return f.stamp(row, source={"scope_token": self.slack.scope_token})

    def test_days_merge_sources_and_date_delayed_tenth_day(self):
        rule = REGISTRY["community.chat_days"]
        for day in range(5):
            self.native_receipt("post", BASE + timedelta(days=day))
        for day in range(4, 9):
            self.slack_receipt("post", BASE + timedelta(days=day))
        self.assertEqual(rule.scan(after=None, until=UNTIL, limit=50)[0], [])
        source_day = BASE + timedelta(days=9)
        captured = BASE + timedelta(days=20)
        receipt = self.slack_receipt("reply", source_day, captured=captured)
        hits, _, _ = rule.scan(after=(captured, None), until=UNTIL, limit=50)
        self.assertEqual([(h.tier, h.became_true_at, h.evidence_ref) for h in hits],
                         [(10, source_day, f"public.post:{receipt.pk}")])
        self.assertFalse(Ledger.objects.exists())
        live_engine(rule)
        live_engine(rule)
        self.assertEqual(f.held_row("community.regular", self.member, 10).metadata["awarded_on"],
                         local_date(source_day).isoformat())
        self.assertFalse(Ledger.objects.exists())
        reviewed = [(self.member.pk, "community.regular", 10, hits[0].evidence_ref, local_date(source_day))]
        self.assertFalse(rule.stale_qualifications(reviewed))
        f.stamp(self.slack, withdrawn_at=timezone.now())
        self.assertEqual(rule.stale_qualifications(reviewed), {(self.member.pk, "community.regular", 10)})

    def test_chat_revalidation_and_withdrawal_across_providers(self):
        rule = REGISTRY["chat.thread_three_repliers"]
        slack = self.slack_receipt("chat.thread", BASE, qualified=True)
        native = self.native_receipt("chat.thread", BASE + timedelta(days=1), qualified=True)
        self.assertEqual(set(rule.qualifying().values_list("pk", flat=True)), {native.pk, slack.pk})
        reviewed = [(self.member.pk, "chat.thread", None, f"community_chat.volunteersourcereceipt:{slack.pk}",
                     local_date(BASE))]
        self.assertEqual(rule.stale_qualifications(reviewed), set())
        identity = (self.member.pk, "chat.thread", None)
        f.stamp(self.slack, observed_at=timezone.now() - timedelta(days=2))
        f.stamp(native, status="withdrawn")
        self.assertEqual(rule.stale_qualifications(reviewed), {identity})
        self.assertEqual(rule.reversals(holders=[identity]), [])
        f.stamp(native, status="recorded")
        f.stamp(self.slack, withdrawn_at=timezone.now())
        self.assertEqual(rule.stale_qualifications(reviewed), {identity})
        self.assertEqual(rule.reversals(holders=[identity]), [])
        f.stamp(native, status="withdrawn")
        self.assertEqual(len(rule.reversals(holders=[identity])), 1)

    def test_shadow_requires_coverage_from_each_supported_provider(self):
        thread = REGISTRY["chat.thread_three_repliers"]
        with patch.object(relay_facts, "shadow_feed_status", return_value="ready"), \
             patch.object(slack_facts, "slack_feed_status", return_value="waiting") as slack:
            self.assertEqual(thread.shadow_source_status(UNTIL), "waiting")
            self.assertEqual(REGISTRY["community.chat_days"].shadow_source_status(UNTIL), "waiting")
            slack.return_value = "ready"
            self.assertEqual(thread.shadow_source_status(UNTIL), "ready")
        with self.settings(COMMUNITY_CHAT_BADGE_SLACK_ENABLED=False, COMMUNITY_CHAT_BADGE_RELAY_CHANNELS={}):
            self.assertEqual(thread.shadow_source_status(UNTIL), "unconfigured")
            self.assertEqual(REGISTRY["community.chat_days"].shadow_source_status(UNTIL), "ready")
