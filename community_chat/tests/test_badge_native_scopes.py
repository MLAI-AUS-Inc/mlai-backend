"""Verified public-room enrollment over the collector HTTP entry points."""

import hashlib
import json
from datetime import timedelta
from uuid import uuid4

from coincurve import PrivateKey
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.tests.test_badge_relay_facts import COMMUNITY, HEALTH, URL, WITHDRAW
from community_chat.volunteer.badges import relay_facts, relay_scopes
from community_chat.volunteer.badges.public_room_scope import BadgePublicRoomScope


class NativeScopeTest(TestCase):
    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.epoch = self.now - timedelta(days=7)
        self.tenant = str(uuid4())
        self.room = str(uuid4())
        self.key = PrivateKey()
        self.pubkey = self.key.public_key_xonly.format().hex()
        self.settings = override_settings(
            COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY,
            COMMUNITY_CHAT_VOLUNTEER_RECEIPT_TOKEN="fixture",
            COMMUNITY_CHAT_BADGE_RELAY_CHANNELS={},
            COMMUNITY_CHAT_BADGE_RELAY_PUBKEY=self.pubkey,
            COMMUNITY_CHAT_BADGE_RELAY_TENANT=self.tenant,
            COMMUNITY_CHAT_BADGE_RELAY_DISCOVERY_FROM=(self.epoch - timedelta(days=1)).isoformat(),
        )
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION="Bearer fixture")
        self.endpoint = URL.replace("facts", "scopes")
        self.origin = hashlib.sha256(b"synthetic accepted origin").hexdigest()

    def envelope(
        self,
        *,
        room=None,
        epoch=None,
        basis="observed",
        origin="",
        update="",
        root="",
        repos=(),
        at=None,
        tenant=None,
        kind="stream",
    ):
        epoch = epoch or self.epoch
        tags = [
            ["t", "mlai-badge-native-scope-v1"],
            ["community", COMMUNITY],
            ["tenant", tenant or self.tenant],
            ["h", room or self.room],
            ["channel_type", kind],
            ["public_from", epoch.strftime("%Y-%m-%dT%H:%M:%S.%fZ")],
            ["basis", basis],
            ["creation_event", origin],
            ["update", update],
            ["update_root", root],
        ]
        tags += [["repo", repo] for repo in repos]
        stamp = int((at or self.epoch).timestamp())
        preimage = json.dumps([0, self.pubkey, stamp, 29878, tags, ""], separators=(",", ":")).encode()
        digest = hashlib.sha256(preimage).digest()
        return {
            "community": COMMUNITY,
            "attestation": {
                "id": digest.hex(),
                "pubkey": self.pubkey,
                "sig": self.key.sign_schnorr(digest).hex(),
                "created_at": stamp,
                "kind": 29878,
                "tags": tags,
                "content": "",
            },
        }

    def post(self, payload, outcome=None, url=None):
        res = self.client.post(url or self.endpoint, payload, format="json")
        if outcome:
            self.assertEqual((res.status_code, res.data), (200, {"outcome": outcome}))
        return res

    def test_attestation_authentication_boundary_and_observed_public_epoch(self):
        data = self.envelope()
        self.client.credentials()
        self.assertEqual(self.post(data).status_code, 403)
        self.client.credentials(HTTP_AUTHORIZATION="Bearer fixture")
        with override_settings(COMMUNITY_CHAT_BADGE_RELAY_TENANT=""):
            self.assertEqual(self.post(data).status_code, 403)
        self.assertEqual(self.post(self.envelope(tenant=str(uuid4()))).status_code, 400)
        self.assertEqual(self.post(self.envelope(epoch=self.epoch - timedelta(days=2))).status_code, 400)
        data["attestation"]["tags"][4][1] = "forum"
        self.assertEqual(self.post(data).status_code, 400)
        self.assertFalse(BadgePublicRoomScope.objects.exists())
        self.post(self.envelope(), "recorded")
        self.post(self.envelope(), "exists")
        self.assertEqual(relay_facts.public_scopes(self.room)[self.room][1], self.epoch)
        fact = {
            "community": COMMUNITY,
            "channel_id": self.room,
            "occurred_at": self.epoch.isoformat(),
            "action": "channel_create",
            "kind": 9007,
            "signer_pubkey": self.pubkey,
            "subject_id": self.room,
            "event_id": self.origin,
        }
        self.assertEqual(self.post(fact, url=URL).data["reason"], "source_unavailable")

    def test_first_seen_withdrawal_old_replay_new_interval_and_idempotent_delayed_close(self):
        ended = self.epoch + timedelta(hours=1)
        withdrawal = {"community": COMMUNITY, "channel_id": self.room, "withdrawn_at": ended.isoformat()}
        self.post(withdrawal, "withdrawn", WITHDRAW)
        self.post(self.envelope(), "superseded")
        self.assertNotIn(self.room, relay_facts.active_public_scopes())
        epoch = ended + timedelta(hours=2)
        self.post(self.envelope(epoch=epoch, at=epoch), "recorded")
        self.post(withdrawal, "withdrawn", WITHDRAW)
        row = BadgePublicRoomScope.objects.get(room_id=self.room)
        self.assertIsNone(row.withdrawn_at)
        self.assertEqual(relay_facts.active_public_scopes()[self.room][1], epoch)
        self.post({**withdrawal, "withdrawn_at": self.now.isoformat()}, "withdrawn", WITHDRAW)
        self.assertNotIn(self.room, relay_facts.active_public_scopes())
        self.post(self.envelope(epoch=epoch, at=self.now), "superseded")
        self.assertFalse(BadgePublicRoomScope.objects.filter(withdrawn_at__isnull=True).exists())

    def test_exact_new_room_origin_binding_and_local_pulse_mapping(self):
        self.post(self.envelope(basis="created", origin=self.origin), "recorded")
        fact = {
            "community": COMMUNITY,
            "channel_id": self.room,
            "occurred_at": self.epoch.isoformat(),
            "action": "channel_create",
            "kind": 9007,
            "signer_pubkey": self.pubkey,
            "subject_id": self.room,
            "event_id": self.origin,
        }
        self.assertEqual(
            self.post({**fact, "event_id": "1" * 64}, url=URL).data["reason"], "source_unavailable"
        )
        self.assertEqual(
            self.post({**fact, "occurred_at": (self.epoch + timedelta(seconds=1)).isoformat()}, url=URL).data[
                "reason"
            ],
            "source_unavailable",
        )
        # This unsigned-in user cannot earn the independently received valid origin.
        self.assertEqual(self.post(fact, url=URL).data["reason"], "member_unavailable")
        self.assertEqual(
            self.post(self.envelope(room=str(uuid4()), update="101", root=self.origin)).status_code, 400
        )
        room = relay_scopes.update_room(101)
        self.assertEqual(room, "ee54fdc6-bcac-59f9-9220-5e431ab4be91")
        self.post(self.envelope(room=room, update="101", root=self.origin), "recorded")
        self.assertFalse(relay_facts.permitted_scope_tokens("chat.pulse"))

    def test_rebinding_resets_only_current_health_and_does_not_resurrect_old_project_evidence(self):
        repo = f"30617:{self.pubkey}:project"
        self.post(self.envelope(repos=[repo]), "recorded")
        token = relay_facts.permitted_scope_tokens("chat.repo")
        health = {
            "community": COMMUNITY,
            "channel_id": self.room,
            "channel_type": "stream",
            "public_from": self.epoch.isoformat(),
            "caught_up_through": (self.epoch + timedelta(days=3)).isoformat(),
        }
        self.post(health, "recorded", HEALTH)
        removed = self.epoch + timedelta(days=4)
        self.post(self.envelope(at=removed), "recorded")
        self.assertFalse(relay_facts.permitted_scope_tokens("chat.repo"))
        self.post(self.envelope(repos=[repo], at=removed + timedelta(seconds=1)), "recorded")
        self.assertNotEqual(token, relay_facts.permitted_scope_tokens("chat.repo"))
        self.assertEqual(self.post(health, url=HEALTH).data["reason"], "source_unavailable")
        self.post(self.envelope(), "superseded")
        self.assertEqual(BadgePublicRoomScope.objects.count(), 1)

    def test_normal_new_room_and_canvas_qualify_and_member_posts_follow_epoch_closure(self):
        from community_chat.models import CommunityChatDevice
        from community_chat.tests.badge_rule_support import make_user
        from community_chat.volunteer.models import VolunteerSourceReceipt

        birth = self.epoch + timedelta(microseconds=123456)
        self.post(self.envelope(epoch=birth, basis="created", origin=self.origin), "recorded")
        people, keys = [], []
        for i in range(6):
            member = make_user()
            key = hashlib.sha256(f"enrolled-room-member:{i}".encode()).hexdigest()
            device = CommunityChatDevice.objects.create(
                user=member, public_key=key, status="verified", verified_at=self.epoch - timedelta(days=1)
            )
            CommunityChatDevice.objects.filter(pk=device.pk).update(created_at=self.epoch - timedelta(days=1))
            people.append(member)
            keys.append(key)

        def fact(action, actor, seconds, *, event=None, subject=None):
            event = event or hashlib.sha256(f"{action}:{actor}:{seconds}".encode()).hexdigest()
            data = {
                "community": COMMUNITY,
                "channel_id": self.room,
                "occurred_at": (birth + timedelta(seconds=seconds)).isoformat(),
                "action": action,
                "kind": relay_facts.KINDS[action][0],
                "signer_pubkey": keys[actor],
                "subject_id": subject or event,
                "event_id": event,
            }
            if action == "channel_join":
                data.update(signer_pubkey=self.pubkey, actor_pubkey=keys[actor])
            self.post(data, "recorded", URL)

        fact("channel_create", 0, 0, event=self.origin, subject=self.room)
        for i in range(1, 6):
            fact("channel_join", i, i, subject=self.room)
        for i in range(1, 4):
            fact("post", i, 10 + i)
        fact("canvas_create", 0, 20, subject=self.room)
        fact("canvas_edit", 1, 21, subject=self.room)
        qualified = VolunteerSourceReceipt.objects.filter(origin=relay_facts.QUALIFIED, status="recorded")
        self.assertEqual(
            set(qualified.values_list("kind", "actor_id")),
            {("chat.channel", people[0].pk), ("chat.canvas", people[0].pk)},
        )
        self.assertEqual(
            set(relay_facts.public_room_posts().values_list("actor_id", flat=True)),
            {m.pk for m in people[1:4]},
        )
        self.post(
            {"community": COMMUNITY, "channel_id": self.room, "withdrawn_at": self.now.isoformat()},
            "withdrawn",
            WITHDRAW,
        )
        self.assertFalse(qualified.exists())
        self.assertFalse(relay_facts.public_room_posts().exists())

    def test_newer_room_does_not_invalidate_completed_coverage_of_existing_room(self):
        end = self.now - timedelta(days=1)
        self.post(self.envelope(), "recorded")
        self.post(
            {
                "community": COMMUNITY,
                "channel_id": self.room,
                "channel_type": "stream",
                "public_from": self.epoch.isoformat(),
                "caught_up_through": end.isoformat(),
            },
            "recorded",
            HEALTH,
        )
        self.assertEqual(relay_facts.shadow_feed_status("chat.channel", end), "ready")
        self.post(self.envelope(room=str(uuid4()), epoch=self.now, at=self.now), "recorded")
        self.assertEqual(relay_facts.shadow_feed_status("chat.channel", end), "ready")
