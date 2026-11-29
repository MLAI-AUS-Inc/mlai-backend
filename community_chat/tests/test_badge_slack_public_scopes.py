"""Signed Slack public-room evidence: authority, exact thresholds and withdrawals."""

from datetime import timedelta
from unittest.mock import Mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from community_chat.tests.badge_rule_support import make_user
from community_chat.volunteer.badges import slack_facts as f
from community_chat.volunteer.badges import slack_public_sync as sync
from community_chat.volunteer.models import VolunteerSourceReceipt
from integrations.services.community_bridge.community_source import (
    authenticated_callback,
)

TEAM = "TWORK"
ROOM = "CPUBLIC"
APP = "ABOT"


@override_settings(
    COMMUNITY_CHAT_BADGE_SLACK_ENABLED=True,
    COMMUNITY_CHAT_BADGE_SLACK_AUTO_JOIN=True,
    MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID=TEAM,
    COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID=TEAM,
    MESSAGE_SYNC_SLACK_APP_ID=APP,
    MESSAGE_SYNC_SLACK_USER_APP_ID="AUSER",
    SLACK_BRIDGE_BOT_TOKEN="fixture",
    SLACK_BRIDGE_BOT_USER_ID="UBOT",
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="badge.test",
)
class PublicSlackBadgeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.now = timezone.now()
        self.start = self.now - timedelta(hours=4)
        self.users = [make_user(slack_id=f"UHUMAN{n}") for n in range(7)]
        self.client = Mock()
        self.client.auth_test.return_value = {
            "ok": True,
            "team_id": TEAM,
            "bot_id": "BTEST",
            "user_id": "UBOT",
        }

    def obj(self, room=ROOM, **other):
        return {
            "id": room,
            "is_channel": True,
            "is_private": False,
            "is_archived": False,
            "is_shared": False,
            "is_ext_shared": False,
            "context_team_id": TEAM,
            "shared_team_ids": [TEAM],
            "is_member": True,
            "created": int(self.start.timestamp()),
            "creator": "UHUMAN0",
            **other,
        }

    def open(self):
        sync._observe(self.obj(), self.start, self.start)
        return f.scopes().get(room_id=ROOM)

    def ts(self, seconds):
        return f.source_ts(self.start + timedelta(seconds=seconds))

    def event(self, kind, *, app=APP, team=TEAM, **fields):
        payload = {
            "type": "event_callback",
            "api_app_id": app,
            "team_id": team,
            "event_id": "EvPublic",
            "event": {"type": kind, "channel": ROOM, **fields},
        }
        with authenticated_callback(payload, app_id=app, received_at=self.now):
            sync.intake(payload, observed=self.now)
        return payload

    def message(self, person, seconds, parent=None, **other):
        ev = {
            "user": f"UHUMAN{person}",
            "ts": self.ts(seconds),
            "channel_type": "channel",
        }
        if parent:
            ev["thread_ts"] = self.ts(parent)
        self.event("message", **{**ev, **other})

    def test_pages_include_new_rooms_join_uses_service_identity_and_private_rooms_never_join(
        self,
    ):
        self.client.conversations_list.side_effect = [
            {
                "ok": True,
                "channels": [
                    self.obj(is_member=False),
                    self.obj("CEXTERNAL", is_ext_shared=True),
                    self.obj("CPRIVATE", is_private=True),
                    self.obj("CARCHIVE", is_archived=True),
                ],
                "response_metadata": {"next_cursor": "opaque" * 30},
            },
            {
                "ok": True,
                "channels": [self.obj("CFUTURE")],
                "response_metadata": {"next_cursor": ""},
            },
        ]
        self.client.conversations_info.return_value = {
            "ok": True,
            "channel": self.obj(is_member=False),
        }
        self.client.conversations_join.return_value = {
            "ok": True,
            "channel": self.obj(),
        }
        sync.tick(client=self.client, now=self.now, limit=1)
        self.assertEqual(f.scopes().get(room_id="").state["cursor"], "opaque" * 30)
        self.client.conversations_join.assert_called_once_with(channel=ROOM)
        self.assertEqual(
            set(f.active_rooms().values_list("room_id", flat=True)), {ROOM}
        )
        sync.tick(client=self.client, now=self.now + timedelta(seconds=1), limit=0)
        self.assertEqual(
            set(f.active_rooms().values_list("room_id", flat=True)), {ROOM, "CFUTURE"}
        )
        self.assertTrue(f.scopes().get(room_id="").covered_through)
        self.assertEqual(f.scopes().get(room_id=ROOM).public_from, self.now)

    def test_wrong_workspace_auth_or_missing_metadata_cannot_enroll(self):
        self.client.auth_test.return_value["team_id"] = "TOTHER"
        self.assertEqual(
            sync.tick(client=self.client)["status"], "workspace_auth_unverified"
        )
        self.client.conversations_list.assert_not_called()
        for obj in (
            self.obj(is_channel=False),
            self.obj(is_private=None),
            self.obj(is_shared=None),
            self.obj(context_team_id="TOTHER"),
            self.obj(shared_team_ids=[TEAM, "TOTHER"]),
        ):
            self.assertFalse(f.is_internal_room(obj, TEAM))

    def test_signed_thread_unique_humans_actual_occurrence_and_out_of_order_retraction(
        self,
    ):
        self.open()
        self.message(0, 1)
        self.message(0, 2, 1)
        self.message(1, 3, 1)
        self.message(1, 4, 1)
        self.message(2, 5, 1)
        self.message(4, 6, 1, bot_id="BBOT")
        self.event(
            "message",
            user="UHUMAN4",
            ts=self.ts(7),
            thread_ts=self.ts(1),
            channel_type="channel",
            app="AUSER",
        )
        self.assertFalse(f.slack_qualifying("chat.thread").exists())
        self.message(3, 8, 1)
        award = f.slack_qualifying("chat.thread").get()
        self.assertEqual(
            (award.actor_id, award.occurred_at), (self.users[0].pk, f.stamp(self.ts(8)))
        )
        self.event(
            "message",
            subtype="message_deleted",
            deleted_ts=self.ts(8),
            channel_type="channel",
        )
        self.message(3, 8, 1)
        self.assertFalse(f.slack_qualifying("chat.thread").exists())
        self.assertFalse(
            f.slack_public_posts().filter(source__event_ts=self.ts(8)).exists()
        )
        self.assertFalse(
            any(
                "text" in row
                for row in VolunteerSourceReceipt.objects.values_list(
                    "source", flat=True
                )
            )
        )

    def test_channel_creation_requires_event_then_five_joins_three_later_posters(self):
        directory = sync._room("")
        f.scopes().filter(pk=directory.pk).update(
            created_at=self.start - timedelta(hours=1)
        )
        self.event(
            "channel_created",
            channel={
                "id": ROOM,
                "creator": "UHUMAN0",
                "created": int(self.start.timestamp()),
            },
        )
        sync._observe(self.obj(), self.now, self.now)
        for person in range(1, 6):
            self.event(
                "member_joined_channel",
                channel_type="C",
                user=f"UHUMAN{person}",
                event_ts=self.ts(person * 2),
            )
        for person in (0, 1, 2, 6):
            self.message(person, 50 + person)
        self.assertFalse(f.slack_qualifying("chat.channel").exists())
        self.message(3, 60)
        self.assertEqual(
            f.slack_qualifying("chat.channel").get().occurred_at, f.stamp(self.ts(60))
        )
        self.event("channel_archive")
        self.assertFalse(f.slack_qualifying("chat.channel").exists())
        self.assertFalse(f.slack_public_posts().exists())
        sync._observe(
            self.obj(),
            self.now + timedelta(seconds=30),
            self.now + timedelta(seconds=30),
        )
        self.message(0, 100)
        self.assertFalse(f.slack_public_posts().exists())

    def test_full_history_and_replies_reconcile_missing_and_skip_private_bot_content(
        self,
    ):
        room = self.open()
        self.client.conversations_info.return_value = {
            "ok": True,
            "channel": self.obj(),
        }
        self.client.conversations_list.return_value = {
            "ok": True,
            "channels": [self.obj()],
        }
        self.client.conversations_history.return_value = {
            "ok": True,
            "messages": [
                {
                    "type": "message",
                    "user": "UHUMAN0",
                    "ts": self.ts(1),
                    "reply_count": 3,
                    "text": "ignored",
                }
            ],
        }
        self.client.conversations_replies.return_value = {
            "ok": True,
            "messages": [
                {
                    "type": "message",
                    "user": f"UHUMAN{n}",
                    "ts": self.ts(n + 1),
                    "thread_ts": self.ts(1),
                }
                for n in (1, 2, 3)
            ],
        }
        for n in range(4):
            sync.tick(client=self.client, now=self.now + timedelta(seconds=n), limit=1)
        self.assertTrue(f.slack_qualifying("chat.thread").exists())
        room.refresh_from_db()
        self.assertEqual(room.covered_through, self.now)
        self.client.conversations_replies.return_value["messages"].pop()
        future = self.now + timedelta(hours=13)
        for n in range(4):
            sync.tick(client=self.client, now=future + timedelta(seconds=n), limit=1)
        self.assertFalse(f.slack_qualifying("chat.thread").exists())

    def test_merge_of_two_peers_recounts_distinct_members_before_award(self):
        self.open()
        self.message(0, 1)
        for n in (1, 2, 3):
            self.message(n, 10 + n, 1)
        self.assertTrue(f.slack_qualifying("chat.thread").exists())
        f.reconcile_account_evidence(self.users[2].pk, target_id=self.users[1].pk)
        self.assertFalse(f.slack_qualifying("chat.thread").exists())
        self.assertEqual(f.slack_rows(self.users[2].pk).count(), 0)

    def test_no_body_cross_team_or_unverified_private_messages_enter_scope(self):
        self.open()
        self.message(1, 2, app_id="AIMPERSONATED", text="private fixture phrase")
        self.event(
            "message",
            team="TOTHER",
            user="UHUMAN2",
            ts=self.ts(3),
            channel_type="channel",
        )
        self.event(
            "message",
            app="AUSER",
            user="UHUMAN4",
            ts=self.ts(4),
            channel_type="channel",
        )
        self.event("message", user="UHUMAN3", ts=self.ts(5), channel_type="group")
        self.assertFalse(f.slack_public_posts().exists())
        self.assertFalse(VolunteerSourceReceipt.objects.filter(origin=f.RAW).exists())

    def test_missing_cursor_and_provider_outage_do_not_advance_coverage(self):
        room = self.open()
        self.client.conversations_list.return_value = {
            "ok": True,
            "channels": [self.obj()],
        }
        self.client.conversations_info.return_value = {
            "ok": True,
            "channel": self.obj(),
        }
        self.client.conversations_history.side_effect = [
            {"ok": True, "messages": [], "has_more": True},
            TimeoutError("private fixture provider message"),
        ]
        sync.tick(client=self.client, now=self.now, limit=1)
        later = self.now + timedelta(seconds=1)
        self.assertEqual(
            sync.tick(client=self.client, now=later, limit=1)["status"], "waiting"
        )
        room.refresh_from_db()
        self.assertIsNone(room.covered_through)
        self.assertEqual(room.state["error"], "incomplete_slack_page")
        later = room.next_scan_at
        self.assertEqual(
            sync.tick(client=self.client, now=later, limit=1)["status"], "waiting"
        )
        room.refresh_from_db()
        self.assertEqual(room.state["error"], "provider_unavailable")
        self.assertNotIn("private fixture", str(room.state))

    def test_close_during_sweep_prevents_history_stale_claim_reopening_and_memberless_credit(
        self,
    ):
        sync._observe(self.obj(is_member=False), self.start, self.start)
        self.message(0, 10)
        self.assertFalse(f.slack_public_posts().exists())
        self.client.conversations_list.return_value = {
            "ok": True,
            "channels": [self.obj()],
        }
        self.client.conversations_info.side_effect = [
            {"ok": True, "channel": self.obj()},
            {"ok": True, "channel": self.obj(is_private=True)},
        ]
        self.client.conversations_history.return_value = {
            "ok": True,
            "messages": [
                {"type": "message", "user": "UHUMAN1", "ts": self.ts(30)},
            ],
        }
        sync.tick(client=self.client, now=self.now, limit=3)
        self.assertFalse(f.active_rooms().exists())
        self.assertFalse(f.slack_public_posts().exists())
        sync._observe(self.obj(), self.now - timedelta(seconds=1), self.start)
        self.assertFalse(f.active_rooms().exists())
        self.client.conversations_join.assert_not_called()

    def test_erasure_recounts_other_owners_and_preserves_unrelated_evidence(self):
        from community_chat.deletion_account import _delete_reviewed

        self.open()
        self.message(0, 1)
        for n in (1, 2, 3):
            self.message(n, 10 + n, 1)
        other = self.obj("COTHER")
        sync._observe(other, self.start, self.start)
        self.event(
            "message",
            channel="COTHER",
            user="UHUMAN0",
            ts=self.ts(1),
            channel_type="channel",
        )
        self.assertEqual(f.slack_public_posts().count(), 5)
        self.assertTrue(f.slack_qualifying("chat.thread").exists())
        removed = f.reconcile_account_evidence(self.users[3].pk, erase=_delete_reviewed)
        self.assertEqual(removed, 1)
        self.assertFalse(f.slack_qualifying("chat.thread").exists())
        self.assertEqual(f.slack_public_posts().count(), 4)

    def test_feed_status_requires_prior_melbourne_midnight_each_enrolled_room_and_full_scan(
        self,
    ):
        from community_chat.volunteer.badges.state import start_of_local_day

        until = start_of_local_day(self.now)
        older = start_of_local_day(until - timedelta(microseconds=1))
        directory = sync._room("")
        f.scopes().filter(pk=directory.pk).update(covered_through=self.now)
        room = self.open()
        f.scopes().filter(pk=room.pk).update(
            public_from=older + timedelta(minutes=1), covered_through=until
        )
        self.assertEqual(
            f.slack_feed_status("community.regular", until), "unconfigured"
        )
        f.scopes().filter(pk=room.pk).update(
            public_from=older, covered_through=until - timedelta(microseconds=1)
        )
        self.assertEqual(f.slack_feed_status("community.regular", until), "waiting")
        f.scopes().filter(pk=room.pk).update(covered_through=until)
        for badge in ("chat.thread", "chat.channel", "community.regular"):
            self.assertEqual(f.slack_feed_status(badge, until), "ready")
        self.assertEqual(f.slack_feed_status("chat.huddle", until), "disabled")
        f.scopes().filter(pk=directory.pk).update(
            covered_through=until - timedelta(microseconds=1)
        )
        self.assertEqual(f.slack_feed_status("chat.thread", until), "waiting")
        f.scopes().filter(pk=directory.pk).update(covered_through=until)
        sync._observe(self.obj("COTHER", is_member=False), self.now, self.now)
        f.scopes().filter(room_id="COTHER").update(public_from=older)
        self.assertEqual(f.slack_feed_status("community.regular", until), "waiting")

    def test_explicit_thread_deletion_during_cursor_scan_recovers_other_threads(self):
        room = self.open()
        self.message(0, 1)
        room.state = {
            "member": True,
            "lease": "one",
            "seen": "scan-one",
            "window": self.now.isoformat(),
            "threads": [self.ts(1), self.ts(9)],
            "history_done": True,
        }
        room.save()
        sync._failure(room, "thread_not_found", 300, self.now)
        room.refresh_from_db()
        self.assertEqual(room.state["threads"], [self.ts(9)])
        self.assertFalse(f.slack_public_posts().exists())
        sync._failure(room, "thread_not_found", 300, self.now)
        room.refresh_from_db()
        self.assertTrue(room.state["verify"])
        self.assertIsNone(room.covered_through)

    def test_auto_join_disabled_requires_existing_membership(self):
        self.client.conversations_list.return_value = {
            "ok": True,
            "channels": [self.obj(is_member=False)],
        }
        self.client.conversations_info.return_value = {
            "ok": True,
            "channel": self.obj(is_member=False),
        }
        with self.settings(COMMUNITY_CHAT_BADGE_SLACK_AUTO_JOIN=False):
            result = sync.tick(client=self.client, now=self.now, limit=1)
        self.assertEqual(result["status"], "waiting")
        self.client.conversations_join.assert_not_called()
        self.client.conversations_history.assert_not_called()
        self.assertFalse(f.active_rooms().exists())

    def test_preserve_proven_qualification_on_outage_recovery_until_real_withdrawal(
        self,
    ):
        room = self.open()
        self.message(0, 1)
        for n in (1, 2, 3):
            self.message(n, 100 + n, 1)
        self.assertEqual(f.slack_qualifying("chat.thread").count(), 1)
        # Absence of credentials, provider freshness or membership cannot revoke.
        room.observed_at = self.now - timedelta(hours=30)
        room.state = {"member": False}
        room.save()
        self.assertFalse(f.slack_qualifying("chat.thread").exists())
        with self.settings(
            COMMUNITY_CHAT_BADGE_SLACK_ENABLED=False,
            MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID="",
        ):
            self.assertEqual(f.slack_retained("chat.thread").count(), 1)
        recovered = self.now + timedelta(minutes=1)
        sync._observe(self.obj(), recovered, recovered)
        room.refresh_from_db()
        self.assertEqual(room.public_from, recovered)
        self.assertEqual(f.slack_retained("chat.thread").count(), 1)
        self.message(5, 120)
        self.assertFalse(
            f.slack_public_posts().filter(actor_id=self.users[5].pk).exists()
        )
        # A successful scan can cover only the new window, and must preserve
        # earlier accepted facts outside it.
        sync._finish_scan(room, {"seen": "after-outage"}, recovered, recovered)
        self.assertEqual(f.slack_retained("chat.thread").count(), 1)
        f.withdraw(room, recovered + timedelta(seconds=1), "closed")
        self.assertFalse(f.slack_retained("chat.thread").exists())

    def bridge(self, person, target, *, old=False):
        from integrations.models import CommunityBridgeIdentityLink

        return CommunityBridgeIdentityLink.objects.create(
            slack_workspace_id=TEAM,
            slack_user_id=f"UHUMAN{person}",
            user=target,
            buzz_pubkey=f"{person + 1:064x}",
            display_name="fixture",
            verification_method="account_challenge",
            verification_reference="fixture-proof",
            verified_at=self.start - timedelta(days=1) if old else self.now,
            revoked_at=self.now if old else None,
        )

    def test_explicit_roo_placeholder_and_verified_bridge_both_resolve_to_founder(self):
        from community_chat.volunteer.badges.member_identity import badge_member_ids
        from core.models import SlackFounderAccountLink

        alias = self.users[0]
        founder = make_user()
        alias.slack_id = None
        alias.save(update_fields=["slack_id"])
        alias = type(alias).objects.create_user(
            email="identity-test@slack.placeholder.com", slack_id="UHUMAN0"
        )
        self.open()
        self.bridge(0, founder)
        self.message(0, 1)
        self.assertFalse(f.slack_public_posts().exists())
        # One person has a previously proven direct Roo user and an independently
        # verified Chat-side account. The link can be proven after the source date.
        SlackFounderAccountLink.objects.create(slack_user=alias, founder_user=founder)
        self.message(0, 1)
        self.assertEqual(f.slack_public_posts().get().actor_id, founder.pk)
        self.assertEqual(
            badge_member_ids([alias.pk, founder.pk]),
            {alias.pk: founder.pk, founder.pk: founder.pk},
        )
        self.message(0, 1)
        self.assertEqual(f.slack_public_posts().count(), 1)

    def test_link_rebinds_old_award_owner_on_source_replay_and_coalesces_two_reply_identities(
        self,
    ):
        from core.models import SlackFounderAccountLink

        self.open()
        self.message(0, 1)
        # Owner and a responder are two database accounts until they prove an explicit association.
        for n in (1, 2, 3):
            self.message(n, 10 + n, 1)
        self.assertEqual(
            f.slack_retained("chat.thread").get().actor_id, self.users[0].pk
        )
        SlackFounderAccountLink.objects.create(
            slack_user=self.users[0], founder_user=self.users[1]
        )
        f.rebind_linked_slack_member(self.users[0].pk, self.users[1].pk)
        self.assertFalse(f.slack_retained("chat.thread").exists())
        self.assertFalse(
            f.slack_public_posts().filter(actor_id=self.users[0].pk).exists()
        )
        self.message(4, 20, 1)
        self.assertEqual(
            f.slack_qualifying("chat.thread").get().actor_id, self.users[1].pk
        )
        self.message(0, 1)
        f.rebind_linked_slack_member(self.users[0].pk, self.users[1].pk)
        self.assertEqual(f.slack_qualifying("chat.thread").count(), 1)

    def test_concurrent_link_after_persisted_receipt_repairs_owner_on_commit(self):
        from core.models import SlackFounderAccountLink

        self.open()
        with self.captureOnCommitCallbacks(execute=True):
            self.message(0, 1)
            SlackFounderAccountLink.objects.create(
                slack_user=self.users[0], founder_user=self.users[1]
            )
        self.assertEqual(f.slack_public_posts().get().actor_id, self.users[1].pk)

    def test_unrelated_reassignment_or_contradictory_event_time_witness_cannot_inherit_history(
        self,
    ):
        room = self.open()
        self.message(0, 1)
        self.users[0].slack_id = None
        self.users[0].save(update_fields=["slack_id"])
        self.bridge(0, self.users[6])
        self.message(0, 1)
        self.assertFalse(f.slack_public_posts().exists())
        self.assertEqual(
            VolunteerSourceReceipt.objects.get(origin=f.RAW).status, "unresolved"
        )
        # A revoked witness positively identifies somebody else at the source time.
        self.bridge(1, self.users[5], old=True)
        self.message(1, 2)
        self.assertFalse(f.slack_public_posts().exists())
        self.assertTrue(room.scope_token)

    def test_canonical_identity_enforces_both_sides_and_refuses_chains(self):
        from community_chat.models import AccountDeletionRequest
        from community_chat.volunteer.badges.member_identity import (
            canonical_badge_member,
        )
        from core.models import AccountBan, SlackFounderAccountLink

        founder = self.users[1]
        alias = type(founder).objects.create_user(
            email="roowitness@slack.placeholder.com", slack_id="UALIAS"
        )
        SlackFounderAccountLink.objects.create(slack_user=alias, founder_user=founder)
        for principal in (alias, founder):
            principal.is_staff = True
            principal.save(update_fields=["is_staff"])
            self.assertIsNone(canonical_badge_member([alias.pk, founder.pk]))
            self.assertEqual(
                canonical_badge_member([alias.pk], staff_ok=True), founder.pk
            )
            principal.is_staff = False
            principal.save(update_fields=["is_staff"])
            ban = AccountBan.objects.create(user=principal, email=principal.email)
            self.assertIsNone(canonical_badge_member([founder.pk]))
            ban.delete()
            deletion = AccountDeletionRequest.objects.create(
                user=principal, scope="shared_mlai_account", policy_version="fixture"
            )
            self.assertIsNone(canonical_badge_member([alias.pk]))
            deletion.delete()
        with self.settings(
            APPLE_IAP_SANDBOX_ACCOUNT_TOKENS=[str(alias.community_chat_profile_id)]
        ):
            self.assertIsNone(canonical_badge_member([founder.pk]))
        self.assertIsNone(canonical_badge_member([alias.pk, self.users[6].pk]))
        SlackFounderAccountLink.objects.create(
            slack_user=founder, founder_user=self.users[2]
        )
        self.assertIsNone(canonical_badge_member([alias.pk]))

    def test_attested_new_channel_creator_can_link_after_birth(self):
        from core.models import SlackFounderAccountLink

        alias = self.users[0]
        founder = make_user()
        self.bridge(0, founder)
        directory = sync._room("")
        f.scopes().filter(pk=directory.pk).update(
            created_at=self.start - timedelta(minutes=10)
        )
        self.event(
            "channel_created",
            channel={
                "id": ROOM,
                "creator": "UHUMAN0",
                "created": int(self.start.timestamp()),
            },
        )
        sync._observe(self.obj(), self.now, self.now)
        self.assertFalse(
            VolunteerSourceReceipt.objects.filter(
                origin=f.RAW, kind="channel_create"
            ).exists()
        )
        SlackFounderAccountLink.objects.create(slack_user=alias, founder_user=founder)
        sync._observe(self.obj(), self.now + timedelta(minutes=1), self.now)
        birth = VolunteerSourceReceipt.objects.get(origin=f.RAW, kind="channel_create")
        self.assertEqual(birth.actor_id, founder.pk)
        self.assertEqual(
            int(birth.occurred_at.timestamp()), int(self.start.timestamp())
        )
