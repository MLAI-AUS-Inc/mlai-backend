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
            set(relay_facts.public_room_posts(fresh=False).values_list("actor_id", flat=True)),
            {m.pk for m in people[1:4]},
        )
        self.post(
            {"community": COMMUNITY, "channel_id": self.room, "withdrawn_at": self.now.isoformat()},
            "withdrawn",
            WITHDRAW,
        )
        self.assertFalse(qualified.exists())
        self.assertFalse(relay_facts.public_room_posts().exists())

    def directory(self, proof_rows, *, through=None, tenant=None):
        through = through or self.now
        lines = "".join(
            f"{room}\t{epoch.strftime('%Y-%m-%dT%H:%M:%S.%fZ')}\t{kind}\t{proof}\n"
            for room, epoch, kind, proof in sorted(proof_rows)
        )
        tags = [
            ["t", "mlai-badge-native-directory-v1"],
            ["community", COMMUNITY],
            ["tenant", tenant or self.tenant],
            ["through", through.strftime("%Y-%m-%dT%H:%M:%S.%fZ")],
            ["count", str(len(proof_rows))],
            ["set_digest", hashlib.sha256(lines.encode()).hexdigest()],
        ]
        stamp = int(self.now.timestamp())
        wire = json.dumps([0, self.pubkey, stamp, 29879, tags, ""], separators=(",", ":")).encode()
        digest = hashlib.sha256(wire).digest()
        return {
            "community": COMMUNITY,
            "attestation": {
                "id": digest.hex(),
                "sig": self.key.sign_schnorr(digest).hex(),
                "pubkey": self.pubkey,
                "kind": 29879,
                "created_at": stamp,
                "tags": tags,
                "content": "",
            },
        }

    def test_current_signed_directory_is_required_including_zero_rooms_and_stale_snapshots(self):
        from community_chat.volunteer.badges import relay_directory

        target = self.endpoint.replace("scopes", "directory")
        empty = self.directory([])
        self.assertEqual(relay_facts.shadow_feed_status("chat.thread", self.now), "waiting")
        self.assertEqual(self.post(self.directory([], tenant=str(uuid4())), url=target).status_code, 400)
        self.post(empty, "recorded", target)
        self.post(empty, "exists", target)
        self.assertEqual(relay_directory.directory_status(self.now), "ready")
        self.assertEqual(relay_facts.shadow_feed_status("chat.thread", self.now), "unconfigured")
        self.post(self.envelope(), "recorded")
        self.assertEqual(relay_directory.directory_status(self.now), "incomplete")
        self.assertEqual(self.post(empty, url=target).status_code, 409)
        self.assertEqual(relay_facts.shadow_feed_status("chat.thread", self.now), "waiting")
        old = self.directory([], through=self.now - timedelta(days=2))
        self.post(old, "superseded", target)
        self.assertEqual(relay_directory.directory_status(self.now + timedelta(days=1)), "stale")

    def test_newer_room_does_not_invalidate_completed_coverage_of_existing_room(self):
        end = self.now - timedelta(days=1)
        target = self.endpoint.replace("scopes", "directory")
        first = self.envelope()
        self.post(first, "recorded")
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
        proof = [(self.room, self.epoch, "stream", first["attestation"]["id"])]
        self.post(self.directory(proof, through=self.now - timedelta(seconds=1)), "recorded", target)
        self.assertEqual(relay_facts.shadow_feed_status("chat.channel", end), "ready")
        room = str(uuid4())
        second = self.envelope(room=room, epoch=self.now, at=self.now)
        self.post(second, "recorded")
        self.assertEqual(relay_facts.shadow_feed_status("chat.channel", end), "waiting")
        proof.append((room, self.now, "stream", second["attestation"]["id"]))
        self.post(self.directory(proof), "recorded", target)
        self.assertEqual(relay_facts.shadow_feed_status("chat.channel", end), "ready")

    def test_manual_room_in_active_policy_requires_its_independent_health_type(self):
        from community_chat.volunteer.badges import relay_directory

        with override_settings(
            COMMUNITY_CHAT_BADGE_RELAY_CHANNELS={self.room: {"public_from": self.epoch.isoformat()}}
        ):
            target = self.endpoint.replace("scopes", "directory")
            signed = self.directory([(self.room, self.epoch, "stream", "manual")])
            self.assertEqual(self.post(signed, url=target).status_code, 409)
            self.post(
                {
                    "community": COMMUNITY,
                    "channel_id": self.room,
                    "channel_type": "stream",
                    "public_from": self.epoch.isoformat(),
                    "caught_up_through": self.now.isoformat(),
                },
                "recorded",
                HEALTH,
            )
            self.post(signed, "recorded", target)
            self.assertEqual(relay_directory.directory_status(self.now), "ready")

    def test_aggregate_audit_distinguishes_access_stale_directory_and_withdrawn_only(self):
        from io import StringIO

        from django.core.management import call_command

        now = self.now
        team = "TSYNTHETIC"
        self.post(self.envelope(), "recorded")
        self.post(
            {"community": COMMUNITY, "channel_id": str(uuid4()), "withdrawn_at": now.isoformat()},
            "withdrawn",
            WITHDRAW,
        )
        with override_settings(
            COMMUNITY_CHAT_BADGE_SLACK_ENABLED=True, MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID=team
        ):
            scope = BadgePublicRoomScope.objects.filter(community=COMMUNITY, provider="slack", workspace=team)
            for i, (member, through, withdrawn) in enumerate(
                ((True, now, None), (False, None, None), (True, self.epoch, None), (False, None, now))
            ):
                scope.create(
                    community=COMMUNITY,
                    provider="slack",
                    workspace=team,
                    room_id=f"CSYNTH{i}",
                    observed_at=now,
                    public_from=self.epoch,
                    covered_through=through,
                    withdrawn_at=withdrawn,
                    state={"member": member, "thread_gap": i == 2},
                )
            scope.create(
                community=COMMUNITY, provider="slack", workspace=team, room_id="", covered_through=self.epoch
            )
            out = StringIO()
            call_command("badge_room_coverage", stdout=out)
            body = out.getvalue()
            self.assertNotIn(self.room, body)
            self.assertNotIn("CSYNTH", body)
            self.assertNotIn(self.pubkey, body)
            data = json.loads(body)["providers"]
            self.assertEqual(
                (
                    data["slack"]["known_open"],
                    data["slack"]["readable"],
                    data["slack"]["pending"],
                    data["slack"]["stale"],
                    data["slack"]["withdrawn"],
                    data["slack"]["thread_history_gaps"],
                    data["slack"]["directory_status"],
                ),
                (3, 1, 1, 1, 1, 1, "stale"),
            )
            self.assertEqual(
                (
                    data["native"]["known_open"],
                    data["native"]["pending"],
                    data["native"]["withdrawn"],
                    data["native"]["directory_status"],
                ),
                (1, 1, 1, "unobserved"),
            )

    def test_missing_directory_or_unavailable_room_pauses_new_awards_and_preserves_existing_holdings(self):
        from community_chat.tests.badge_rule_support import make_user
        from community_chat.volunteer.models import VolunteerSourceReceipt

        first = self.envelope()
        self.post(first, "recorded")
        member = make_user()
        token = relay_facts.scope_token(self.room, self.epoch.isoformat())
        row = VolunteerSourceReceipt.objects.create(
            community=COMMUNITY,
            actor=member,
            origin=relay_facts.QUALIFIED,
            status="recorded",
            kind="chat.thread",
            occurred_at=self.epoch,
            source_key="synthetic-native-qualification",
            source={"channel_id": self.room, "epoch": self.epoch.isoformat(), "scope_token": token},
        )
        VolunteerSourceReceipt.objects.filter(pk=row.pk).update(updated_at=self.epoch)
        self.assertFalse(relay_facts.native_qualifying("chat.thread").exists())
        self.assertTrue(relay_facts.native_retained("chat.thread").exists())
        sample = self.directory([(self.room, self.epoch, "stream", first["attestation"]["id"])])
        self.post(sample, "recorded", self.endpoint.replace("scopes", "directory"))
        self.assertFalse(relay_facts.native_qualifying("chat.thread").exists())
        self.post(
            {
                "community": COMMUNITY,
                "channel_id": self.room,
                "channel_type": "stream",
                "public_from": self.epoch.isoformat(),
                "caught_up_through": self.now.isoformat(),
            },
            "recorded",
            HEALTH,
        )
        self.assertTrue(relay_facts.native_qualifying("chat.thread").exists())
        row.refresh_from_db()
        self.assertGreater(row.updated_at, self.epoch)
        with override_settings(COMMUNITY_CHAT_BADGE_RELAY_DISCOVERY_FROM=""):
            self.assertFalse(relay_facts.native_qualifying("chat.thread").exists())
            self.assertTrue(relay_facts.native_retained("chat.thread").exists())
        self.post(
            {"community": COMMUNITY, "channel_id": self.room, "withdrawn_at": self.now.isoformat()},
            "withdrawn",
            WITHDRAW,
        )
        self.assertFalse(relay_facts.native_retained("chat.thread").exists())
