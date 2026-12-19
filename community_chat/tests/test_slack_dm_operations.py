"""Synthetic compose, revocation and receipt regression checks."""
import uuid
from unittest.mock import patch

from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from community_chat.models import CommunityChatDevice
from community_chat.tests.test_slack_dm_io_authority import SlackDmIoAuthorityFixture
from integrations.services import slack_dm_mirror as dm, slack_dm_operations as ops


class ComposeTests(SlackDmIoAuthorityFixture, TestCase):
    def request(self, ids=None, request_id=None):
        self.grant.refresh_from_db()
        return ops.request_compose(self.grant, self.owner_key, ids or ["UOTHER"], request_id)

    @patch.object(dm.BuzzBridgeClient, "provision_private_conversation")
    @patch.object(dm, "WebClient")
    def test_lost_response_reuses_registration_without_history(self, web, provision):
        web.return_value.users_info.side_effect = lambda user: {"user": {"id": user, "team_id": "TIOAUTH"}}
        web.return_value.conversations_open.return_value = {"channel": {"id": "DNEW", "user": "UNEW"}}
        provision.return_value = {"channel_id": str(uuid.uuid4())}
        status, op = self.request(["UNEW"])
        self.assertEqual(status, 202)
        self.assertEqual(self.request(["UNEW", "UNEW"]), (status, op))
        web.assert_not_called()
        self.assertTrue(ops.process_compose())
        self.assertFalse(ops.process_compose())
        status, room = self.request(["UNEW"], op["request_id"])
        self.assertEqual((status, room.get("state")), (200, "ready"), room)
        self.assertEqual(self.request(["UNEW"]), (200, room))
        provision.assert_called_once()
        web.return_value.chat_postMessage.assert_not_called()
        self.grant.conversations.filter(slack_conversation_id="DNEW").update(participant_hash="changed")
        self.assertEqual(self.request(["UNEW"], op["request_id"])[0], 409)

    @patch.object(dm.BuzzBridgeClient, "provision_private_conversation")
    @patch.object(dm, "WebClient")
    def test_c_prefixed_group_requires_slack_type_and_exact_participants(self, web, provision):
        client = web.return_value
        client.users_info.side_effect = lambda user: {"user": {"id": user, "team_id": "TIOAUTH"}}
        client.conversations_open.return_value = {"channel": {"id": "CGROUP"}}
        client.conversations_info.return_value = {"channel": {"id": "CGROUP", "is_channel": True}}
        provision.return_value = {"channel_id": str(uuid.uuid4())}
        def open_group():
            return dm.open_slack_dm(
                self.grant, slack_user_ids=["UOTHER", "UNEW"],
                authenticated_public_key=self.owner_key,
            )

        with self.assertRaisesRegex(dm.SlackDmMirrorError, "unsupported conversation"):
            open_group()
        client.conversations_members.assert_not_called()
        client.conversations_info.return_value = {
            "channel": {"id": "CGROUP", "is_mpim": True, "is_ext_shared": True},
        }
        with self.assertRaisesRegex(dm.SlackDmMirrorError, "unsupported conversation"):
            open_group()
        client.conversations_info.return_value = {
            "channel": {"id": "CGROUP", "is_channel": True, "is_mpim": True, "members": []},
        }
        client.conversations_members.return_value = {"members": ["UOWNER", "UOTHER", "UUNEXPECTED"]}
        with self.assertRaisesRegex(dm.SlackDmMirrorError, "unsupported conversation"):
            open_group()
        provision.assert_not_called()
        client.conversations_members.return_value = {"members": ["UOWNER", "UOTHER", "UNEW"]}
        result = open_group()
        self.assertEqual(result["slack_conversation_id"], "CGROUP")
        room = self.grant.conversations.get(slack_conversation_id="CGROUP")
        self.assertEqual(dm.conversation_kind(room), "mpim")
        self.assertEqual(set(room.participant_slack_ids), {"UOWNER", "UOTHER", "UNEW"})
        provision.assert_called_once()
        client.chat_postMessage.assert_not_called()

    @patch.object(dm, "open_slack_dm")
    def test_revoked_device_never_reaches_provider(self, open_dm):
        self.request()
        CommunityChatDevice.objects.filter(user=self.user).update(revoked_at=timezone.now())
        ops.process_compose()
        open_dm.assert_not_called()
        with self.assertRaises(dm.SlackDmMirrorAuthorizationError):
            self.request()

    @patch.object(dm, "open_slack_dm")
    def test_consent_change_discards_queued_operation(self, open_dm):
        _, op = self.request()
        self.grant.consented_at = timezone.now()
        self.grant.save()
        ops.process_compose()
        open_dm.assert_not_called()
        self.assertEqual(self.request(request_id=op["request_id"])[0], 409)

    @override_settings(MESSAGE_SYNC_DM_COMPOSE_ENABLED=True)
    def test_post_and_status_route_share_one_claim_and_never_trust_body_device(self):
        from rest_framework.test import APIRequestFactory, force_authenticate
        from community_chat.slack_views import SlackDmStartView

        def post(**params):
            request = APIRequestFactory().post("/", params, format="json")
            request.community_chat_public_key = self.owner_key
            force_authenticate(request, user=self.user)
            return SlackDmStartView.as_view()(request)

        created = post(slack_user_ids=["UOTHER"], resumable=True, owner_pubkey="b" * 64)
        self.assertEqual(created.status_code, 202)
        resumed = post(action="compose_status", recipients=["UOTHER"], resumable=True)
        self.assertEqual(resumed.data, created.data)
        self.assertEqual(resumed["Cache-Control"], "private, no-store")
        self.assertEqual(ops._claim()[2]["device"], self.owner_key)
        self.assertIsNone(ops._claim())

    def test_status_only_never_enqueues(self):
        self.assertEqual(ops.request_compose(self.grant, self.owner_key, ["UOTHER"], lookup_only=True)[0], 409)
        self.assertFalse(ops.process_compose())

    @override_settings(MESSAGE_SYNC_DM_PRIORITY_ENABLED=True)
    def test_owner_echo_settles_lost_ack_before_repost(self):
        room = self.conversation
        event = "e" * 64
        row = room.deliveries.create(
            source_platform="buzz", source_author_id=self.owner_key, source_message_id=event,
            operation="create", encrypted_text="fixture", available_at=timezone.now(),
            metadata={"participant_hash": room.participant_hash, "client_msg_id": "client"},
        )
        echo = {"operation": "create", "source_author_id": "UOTHER", "client_msg_id": "client",
                "slack_target_ts": "1787901200.000100"}
        dm._is_slack_echo(room, echo)
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")
        self.assertTrue(dm._is_slack_echo(room, dict(echo, source_author_id="UOWNER")))
        row.refresh_from_db()
        self.assertEqual((row.status, row.encrypted_text), ("completed", ""))
        self.assertEqual(row.metadata["slack_ts"], echo["slack_target_ts"])
        self.assertEqual(dm._claim_ready_private_delivery_batch(limit=1), [])

    def test_claim_is_exclusive(self):
        self.request()
        self.assertTrue(ops._claim())
        self.assertIsNone(ops._claim())

    @override_settings(MESSAGE_SYNC_DM_PRIORITY_ENABLED=True)
    @patch.object(dm, "_lock_slack_grant_api_authority")
    def test_interactive_priority_defers_history_before_locks(self, lock):
        from integrations.services.message_sync.scheduler import BudgetDeferred
        ops.prioritize_user(self.user.pk)
        self.addCleanup(ops.cache.delete, f"dm-interactive:{self.user.pk}")
        authority = dm._capture_slack_grant_api_authority(self.grant)
        with self.assertRaises(BudgetDeferred):
            dm._call_slack_with_grant_authority(authority, "conversations_history", required_scopes=set())
        lock.assert_not_called()

    @override_settings(MESSAGE_SYNC_DM_PRIORITY_ENABLED=True, MESSAGE_SYNC_ENABLED=True, MESSAGE_SYNC_SLACK_APP_ID="ATEST")
    @patch.object(dm, "WebClient")
    def test_repeated_relay_callback_posts_once_and_reports_provider_receipt(self, web):
        self.addCleanup(ops.cache.delete, f"dm-interactive:{self.user.pk}")
        room = self.conversation
        room.participant_buzz_pubkeys = [self.owner_key, "a" * 64]
        room.participant_identity_map = {"UOWNER": self.owner_key, "UOTHER": "a" * 64}
        room.save()
        event = "b" * 64
        payload = {
            "source_channel_id": str(room.mlai_channel_id),
            "normalized_event": {"source_message_id": event, "delivery_type": "create",
                                 "source_author_id": self.owner_key, "text": "synthetic message"},
        }
        def status():
            return ops.delivery_receipts(self.user, self.owner_key, room.mlai_channel_id, [event])["deliveries"][event]

        web.return_value.chat_postMessage.return_value = {"ts": "1787901200.000100"}
        web.return_value.conversations_members.return_value = {"members": ["UOWNER", "UOTHER"]}
        self.assertEqual(dm.ingest_mlai_dm_event(payload)["status"], "enqueued")
        self.assertEqual(dm.ingest_mlai_dm_event(payload)["status"], "queued")
        self.assertEqual(status(), "pending")
        self.assertEqual(dm.process_ready_deliveries(limit=1), 1)
        self.assertEqual(status(), "confirmed")
        self.assertEqual(dm.ingest_mlai_dm_event(payload)["status"], "duplicate")
        self.assertEqual(dm.process_ready_deliveries(limit=1), 0)
        web.return_value.chat_postMessage.assert_called_once()

    def test_only_matching_device_audience_and_slack_timestamp_confirm(self):
        room = self.conversation
        room.participant_buzz_pubkeys = [self.owner_key]
        room.save()
        event = "b" * 64
        def read():
            return ops.delivery_receipts(self.user, self.owner_key, room.mlai_channel_id, [event])["deliveries"][event]
        self.assertEqual(read(), "unconfirmed")
        row = room.deliveries.create(
            source_platform="buzz", source_author_id=self.owner_key, source_message_id=event,
            operation="create", encrypted_text="", available_at=timezone.now(),
            metadata={"participant_hash": room.participant_hash},
        )
        self.assertEqual(read(), "pending")
        row.status = "completed"
        row.save()
        self.assertEqual(read(), "unconfirmed")
        row.metadata["slack_ts"] = "1234567890.123456"
        row.save()
        self.assertEqual(read(), "confirmed")
        row.source_author_id = "c" * 64
        row.save()
        self.assertEqual(read(), "unconfirmed")
        row.source_author_id = self.owner_key
        row.metadata["participant_hash"] = "old"
        row.save()
        self.assertEqual(read(), "unconfirmed")


class ComposeContentionTests(SlackDmIoAuthorityFixture, TransactionTestCase):
    """Exercise independent row locks on PostgreSQL."""

    def hold_row(self, model, pk):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from django.db import connection, transaction

        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks")
        pool = ThreadPoolExecutor(max_workers=1)
        locked, release = Event(), Event()

        def hold():
            try:
                with transaction.atomic():
                    model.objects.select_for_update().get(pk=pk)
                    locked.set()
                    release.wait(10)
            finally:
                connection.close()

        future = pool.submit(hold)
        self.addCleanup(pool.shutdown)
        self.addCleanup(future.result)
        self.addCleanup(release.set)
        self.assertTrue(locked.wait(3))
        return release

    def test_busy_connection_reports_waiting_without_enqueuing_twice(self):
        from time import monotonic
        release = self.hold_row(type(self.connection), self.connection.pk)
        started = monotonic()
        self.assertEqual(
            ops.request_compose(self.grant, self.owner_key, ["UOTHER"]),
            (202, {"state": "waiting"}),
        )
        self.assertLess(monotonic() - started, 2)
        release.set()

    def test_valid_owner_identity_ignores_unrelated_conversation_lock(self):
        from time import monotonic
        self.hold_row(type(self.conversation), self.conversation.pk)
        started = monotonic()
        _, repaired, matches = dm.ensure_owner_identity(self.grant, authenticated_public_key=self.owner_key)
        self.assertEqual((repaired, matches), (False, True))
        self.assertLess(monotonic() - started, 2)
