"""Database-free regression checks for linked public channel moderation."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from core.models import User
from integrations.services import external_connectors as connectors, slack_chat_setup as setup, slack_dm_mirror as dm
from integrations.services.community_bridge import moderation as broker
from integrations.services.message_sync import slack_client

TEAM = "TTEST"
CHANNEL = "CTEST"
TS = "1740012345.123456"
ROOT = "1740011122.123456"
ROOM = "00000000-0000-4000-8000-000000000001"
EVENT = "a3" * 32
DEVICE = "b4" * 32


@override_settings(
    SLACK_OWNER_INVENTORY_ENABLED=True, MESSAGE_SYNC_ENABLED=True, MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID=TEAM,
    MESSAGE_SYNC_SLACK_USER_APP_ID="AMEMBER", SLACK_MEMBER_CHANNEL_ALLOWED_IDS="",
    SLACK_CHAT_MODERATION_CHANNEL_IDS=[CHANNEL], SLACK_CHAT_MODERATION_USER_ID="UADMIN",
    SLACK_CHAT_MODERATION_USER_TOKEN="xoxp-test-delegated", SLACK_CHAT_MODERATION_APP_ID="AADMIN",
)
class ModeratedDeletionTests(SimpleTestCase):
    def setUp(self):
        def mock(obj, name, **kwargs):
            return self.enterContext(patch.object(obj, name, **kwargs))

        self.user = SimpleNamespace(pk=5)
        self.key = uuid4()
        self.channel = broker.CommunityBridgeChannel(
            pk=7, slack_workspace_id=TEAM, slack_channel_id=CHANNEL, audience="community",
            destination_platform="buzz", destination_channel_id=ROOM, slack_seen_at=timezone.now(),
        )
        self.link = broker.CommunityBridgeMessageLink(
            pk=9, channel=self.channel, source_platform="slack", source_author_id="UAUTHOR",
            source_channel_id=CHANNEL, source_message_id=TS, source_parent_message_id=ROOT,
            destination_platform="buzz", destination_channel_id=ROOM, destination_message_id=EVENT,
        )
        self.save = mock(self.link, "save")
        mock(broker, "transaction")
        self.authority = mock(broker.member_audiences, "_lock_authority")
        self.enterContext(patch("community_chat.models.ChatRole.objects"))
        self.roster = self.enterContext(patch("roo.models.PointsAdmin.objects"))
        self.state = mock(broker.BridgeSyncState, "objects")
        self.state.filter.return_value.exists.return_value = False
        self.private = mock(broker.SlackDmMirrorConversation, "objects")
        self.private.filter.return_value.exists.return_value = False
        self.device = mock(broker.permissions, "verified_device_user", return_value=self.user)
        self.role = mock(broker.permissions, "can_delete_channel_messages", return_value=True)
        self.channels = mock(broker.CommunityBridgeChannel, "objects")
        self.channels.select_for_update.return_value.filter.return_value.first.return_value = self.channel
        links = mock(broker.CommunityBridgeMessageLink, "objects")
        links.select_for_update.return_value.filter.return_value.first.return_value = self.link
        self.requests = mock(broker.Request, "objects")
        self.requests.get_or_create.side_effect = self.record
        self.rows = {}
        self.finish = mock(broker, "_complete_request", side_effect=self.finish_request)
        self.failed = mock(broker, "_fail_request")
        self.enqueue = mock(broker, "ingest_inbound_event", return_value={"status": "enqueued"})
        self.connections = mock(broker.ExternalServiceConnection, "objects")
        self.connection = SimpleNamespace(
            scopes=["chat:write", "channels:read"], access_token="xoxp-test-own", token_expires_at=None,
            provider_metadata={"token_source": "authed_user", "authed_user": {"id": "UMOD"}},
        )
        self.query = self.connections.select_for_update.return_value.filter
        self.query.return_value.order_by.return_value.first.return_value = self.connection
        self.generation = mock(broker, "current_slack_oauth_generation", return_value=0)
        self.identity = mock(broker.CommunityBridgeIdentityLink, "objects")
        self.identity.select_for_update.return_value.filter.return_value.exists.return_value = True
        self.sdk = mock(broker, "WebClient")
        self.client = mock(broker, "budgeted_client").return_value
        self.client.auth_test.return_value = {"ok": True, "team_id": TEAM, "user_id": "UADMIN"}
        self.info = dict(id=CHANNEL, is_channel=True, is_archived=False, is_private=False)
        self.client.conversations_info.return_value = {"ok": True, "channel": self.info}
        self.client.chat_delete.return_value = {"ok": True, "channel": CHANNEL, "ts": TS, "text": "sensitive"}

    def record(self, *, user, idempotency_key, defaults):
        created = idempotency_key not in self.rows
        request = self.rows.setdefault(idempotency_key, SimpleNamespace(
            pk=len(self.rows) + 1, refresh_from_db=Mock(), **defaults,
        ))
        return request, created

    @staticmethod
    def finish_request(request, *, status, provider_response):
        request.status, request.provider_response = status, provider_response

    def delete(self):
        return broker.delete_moderated_slack_message(
            user=self.user, device_public_key=DEVICE, link=self.link, idempotency_key=self.key,
        )

    def native(self):
        self.link.source_platform, self.link.destination_platform = "buzz", "slack"
        self.link.source_channel_id, self.link.destination_channel_id = ROOM, CHANNEL
        self.link.source_message_id, self.link.destination_message_id = EVENT, TS
        self.link.source_author_id = "c5" * 32

    def test_delete_exact_slack_reply_and_queue_one_content_free_mirror_command(self):
        self.assertEqual(self.delete().status, "succeeded")
        self.client.chat_delete.assert_called_once_with(channel=CHANNEL, ts=TS)
        self.assertEqual(self.sdk.call_args.kwargs["token"], "xoxp-test-delegated")
        self.connections.select_for_update.assert_not_called()
        self.assertIsNotNone(self.link.source_deleted_at)
        self.assertIsNone(self.link.destination_deleted_at)
        self.enqueue.assert_called_once()
        self.assertEqual(self.enqueue.call_args.kwargs["normalized_event"], dict(
            delivery_type="delete", source_channel_id=CHANNEL, source_message_id=TS,
            source_author_id="UAUTHOR", text="", attachments=[],
        ))
        receipt = self.rows[self.key].provider_response
        self.assertEqual(receipt["actor"], "UADMIN")
        self.assertNotIn("sensitive", str(receipt))
        self.assertNotIn("xoxp", str(receipt))

    @override_settings(SLACK_CHAT_MODERATION_CHANNEL_IDS=["COTHER"])
    def test_native_post_uses_own_identity_and_never_queues_a_forged_bridge_delete(self):
        self.native()
        self.client.auth_test.return_value["user_id"] = "UMOD"
        self.assertEqual(self.delete().status, "succeeded")
        self.assertEqual(self.query.call_args.kwargs["user"], self.user)
        self.assertEqual(self.sdk.call_args.kwargs["token"], "xoxp-test-own")
        self.client.chat_delete.assert_called_once_with(channel=CHANNEL, ts=TS)
        self.assertIsNone(self.link.source_deleted_at)
        self.assertIsNotNone(self.link.destination_deleted_at)
        self.enqueue.assert_not_called()

    def test_sdk_sends_only_the_reply_timestamp_and_reads_the_actual_response_shape(self):
        # Keep the real SDK and admission wrapper. Stop at the HTTP transport.
        calls = []
        def transport(*, url, args):
            parsed = urlsplit(url)
            method = parsed.path.rsplit("/", 1)[-1]
            params = dict(parse_qsl(parsed.query))
            params.update(args.get("params") or {})
            calls.append((method, params))
            body = {
                "auth.test": {"team_id": TEAM, "user_id": "UADMIN"},
                "conversations.info": {"channel": self.info},
                "chat.delete": {"channel": CHANNEL, "ts": TS, "message": {"text": "removed"}},
            }[method]
            return {"status": 200, "headers": {}, "body": json.dumps({"ok": True, **body})}

        with (
            patch.object(broker, "WebClient", WebClient),
            patch.object(broker, "budgeted_client", slack_client.budgeted_client),
            patch.object(slack_client, "admit_request"),
            patch.object(slack_client.telemetry, "record"),
            patch.object(WebClient, "_perform_urllib_http_request", side_effect=transport),
        ):
            self.assertEqual(self.delete().status, "succeeded")
        self.assertEqual([method for method, _ in calls], ["auth.test", "conversations.info", "chat.delete"])
        self.assertEqual(calls[-1][1], {"channel": CHANNEL, "ts": TS})
        self.assertNotIn("message", self.rows[self.key].provider_response)

    def test_durable_proof_bound_to_exact_pair_and_authenticated_account(self):
        self.native()
        self.assertFalse(broker.has_confirmed_slack_deletion(user=self.user, link=self.link))
        self.delete()
        self.requests.filter.return_value.exists.return_value = True
        self.assertTrue(broker.has_confirmed_slack_deletion(user=self.user, link=self.link))
        self.requests.filter.assert_called_once_with(
            user=self.user, message_link_id=9, slack_workspace_id=TEAM, slack_channel_id=CHANNEL,
            slack_message_id=TS, buzz_event_id=EVENT, status="succeeded", completed_at__isnull=False,
            provider_response__operation="channel_moderation_v1", provider_response__ok=True,
            provider_response__channel=CHANNEL, provider_response__ts=TS,
            provider_response__room=ROOM, provider_response__origin="buzz",
        )
        self.link.destination_channel_id = "COTHER"
        self.assertFalse(broker.has_confirmed_slack_deletion(user=self.user, link=self.link))

    def test_retry_after_mirror_outage_only_enqueues_again(self):
        self.enqueue.side_effect = [broker.DatabaseError(), {"status": "enqueued"}]
        with self.assertRaises(broker.SlackDeletionError) as error:
            self.delete()
        self.assertEqual(error.exception.code, "slack_mirror_delete_pending")
        self.requests.filter.return_value.exists.return_value = True
        self.assertEqual(self.delete().status, "succeeded")
        self.client.chat_delete.assert_called_once()
        self.assertEqual(self.enqueue.call_args_list[0], self.enqueue.call_args_list[1])

    def test_duplicate_clicks_and_conflicting_idempotency_key(self):
        self.native()
        self.requests.filter.return_value.exists.return_value = True
        result = self.delete()
        self.assertEqual(self.delete(), result)
        self.link.source_message_id = "d6" * 32
        with self.assertRaises(broker.SlackDeletionError) as caught:
            self.delete()
        self.assertEqual(caught.exception.code, "idempotency_conflict")
        self.client.chat_delete.assert_called_once()

    def test_role_revocation_or_rebound_device_prevents_provider_mutation(self):
        self.device.return_value = SimpleNamespace(pk=6)
        with self.assertRaises(broker.SlackDeletionError):
            self.delete()
        self.device.return_value = self.user
        self.role.side_effect = [True, True, False]
        with self.assertRaises(broker.SlackDeletionError):
            self.delete()
        self.client.chat_delete.assert_not_called()
        self.save.assert_not_called()

    @override_settings(SLACK_CHAT_MODERATION_CHANNEL_IDS=[])
    def test_no_delegation_or_token_substitution_on_stale_own_authority(self):
        for key, value in (("scopes", ["channels:read"]), ("token_expires_at", timezone.now()),
                           ("provider_metadata", {"token_source": "bot"})):
            with self.subTest(key=key), patch.object(self.connection, key, value), self.assertRaises(broker.SlackDeletionError):
                self.delete()
        self.generation.return_value = 1
        with self.assertRaises(broker.SlackDeletionError):
            self.delete()
        self.sdk.assert_not_called()
        self.enqueue.assert_not_called()

    @override_settings(SLACK_CHAT_MODERATION_CHANNEL_IDS=[])
    def test_only_current_moderation_grant_can_replace_a_missing_link(self):
        linked = self.identity.select_for_update.return_value.filter.return_value.exists
        linked.return_value = False
        self.connection.organization_id = None
        self.client.auth_test.return_value["user_id"] = "UMOD"
        metadata = self.connection.provider_metadata
        grant = setup.moderation_stamp(self.user, TEAM, "UMOD", 0)
        for change in (None, {"actor": "UOTHER"}, {"workspace": "TOTHER"}, {"generation": 1}, {"user_id": 6}):
            if change:
                metadata[setup.MODERATION_KEY] = {**grant, **change}
            with self.assertRaises(broker.SlackDeletionError):
                self.delete()
        metadata[setup.MODERATION_KEY] = grant
        linked.side_effect = [False, True]
        with self.assertRaises(broker.SlackDeletionError):
            self.delete()
        linked.side_effect = None
        with patch.object(setup, "check_moderation_owner", side_effect=dm.SlackSetupError("identity_conflict")), \
                self.assertRaises(broker.SlackDeletionError):
            self.delete()
        self.sdk.assert_not_called()
        with patch.object(setup, "check_moderation_owner") as check:
            self.assertEqual(self.delete().status, "succeeded")
            check.assert_called_once_with(self.user, TEAM, "UMOD")
        self.client.auth_test.assert_called_once()
        self.client.chat_delete.assert_called_once_with(channel=CHANNEL, ts=TS)
        self.identity.create.assert_not_called()

    def test_oauth_marker_cannot_come_from_provider_or_displace_a_wider_credential(self):
        user = User(pk=5, is_active=True)
        state = {"flow": setup.MODERATION_FLOW, "slack_session_id": str(uuid4()), "slack_workspace": TEAM}
        actor = {"id": "UMOD", "access_token": "xoxp-test-own", "scope": "channels:read,chat:write"}
        token = {"team": {"id": TEAM}, "authed_user": actor, setup.MODERATION_KEY: {"forged": True}}
        users = self.enterContext(patch.object(User, "objects"))
        users.select_for_update.return_value.get.return_value = user
        self.enterContext(patch.object(connectors, "transaction"))
        self.enterContext(patch.object(connectors.SlackDmMirrorGrant, "objects"))
        self.enterContext(patch("integrations.services.source_accounts.preserve_report_account"))
        save = self.enterContext(patch.object(connectors.ExternalServiceConnection, "save"))
        session = self.enterContext(patch.object(setup, "session_current", return_value=True))
        owner = self.enterContext(patch.object(setup, "check_moderation_owner"))

        def store(context=state):
            return connectors._store_slack_connection(user, None, token, expected_generation=0, moderation_state=context)

        for obj, field, value in ((actor, "scope", ""), (actor, "scope", "channels:read"),
                                  (actor, "access_token", "xoxb-test"), (state, "slack_workspace", "TOTHER")):
            with patch.dict(obj, {field: value}), self.assertRaises(connectors.ConnectorOAuthError):
                store()
        owner.side_effect = dm.SlackSetupError("identity_conflict")
        with self.assertRaises(connectors.SlackIdentityConflict):
            store()
        owner.side_effect = None
        session.return_value = False
        with self.assertRaises(connectors.ConnectorOAuthError):
            store()
        session.return_value = True
        existing = connectors.ExternalServiceConnection(user=user, external_account_id=TEAM, scopes=["im:history"])
        cohort = self.query.return_value.order_by.return_value
        cohort.__iter__.return_value = [existing]
        with self.assertRaises(connectors.ConnectorOAuthError):
            store()
        cohort.__iter__.return_value = []
        save.assert_not_called()
        connection = store()
        owner.assert_called_with(user, TEAM, "UMOD")
        session.assert_called_with(user.pk, state["slack_session_id"], moderation=True)
        self.assertEqual(connection.provider_metadata[setup.MODERATION_KEY], setup.moderation_stamp(user, TEAM, "UMOD", 0))
        self.assertNotIn(setup.MODERATION_KEY, store(None).provider_metadata)

    def test_delete_only_identity_cannot_supersede_revoked_or_conflicting_roster_identity(self):
        revoked = self.identity.filter.return_value.exclude.return_value.exists
        roster = self.roster.filter.return_value.exclude.return_value.exists
        with patch.object(setup, "check_owner") as check:
            revoked.return_value = roster.return_value = False
            setup.check_moderation_owner(self.user, TEAM, "UMOD")
            check.assert_called_once_with(self.user, TEAM, "UMOD")
            self.identity.filter.return_value.exclude.assert_called_with(user_id=5, revoked_at__isnull=True)
            for conflict in (revoked, roster):
                conflict.return_value = True
                with self.assertRaises(dm.SlackSetupError):
                    setup.check_moderation_owner(self.user, TEAM, "UMOD")
                conflict.return_value = False

    def test_unverified_channel_workspace_and_token_are_rejected_before_write(self):
        for item, field, value in (
            (self.channel, "enabled", False), (self.channel, "sync_deletes", False),
            (self.channel, "slack_workspace_id", "TOTHER"), (self.channel, "slack_archived", True),
            (self.link, "source_message_id", "reaction:unsafe"), (self.link, "destination_channel_id", "other"),
        ):
            with self.subTest(field=field), patch.object(item, field, value), self.assertRaises(broker.SlackDeletionError):
                self.delete()
        self.sdk.assert_not_called()
        for item, change in (
            (self.info, {"is_private": True}), (self.info, {"is_shared": True}),
            (self.info, {"id": "COTHER"}), (self.info, {"is_archived": True}),
            (self.client.auth_test.return_value, {"team_id": "TOTHER"}),
            (self.client.auth_test.return_value, {"user_id": "UOTHER"}),
            (self.client.auth_test.return_value, {"bot_id": "BBOT"}),
        ):
            with self.subTest(change=change), patch.dict(item, change), self.assertRaises(broker.SlackDeletionError):
                self.delete()
        self.client.chat_delete.assert_not_called()

    def test_locked_mapping_rejects_paused_revoked_private_or_unacknowledged_members_room(self):
        for manager in (self.state, self.private):
            manager.filter.return_value.exists.return_value = True
            with self.assertRaises(broker.SlackDeletionError):
                self.delete()
            manager.filter.return_value.exists.return_value = False
        self.channel.audience = "members"
        with patch.object(broker.member_audiences, "current_audience_keys") as audience:
            for keys in (None, [], ["c3" * 32], [DEVICE]):
                audience.return_value = keys
                with self.assertRaises(broker.SlackDeletionError):
                    self.delete()
            self.sdk.assert_not_called()
            self.channel.audience_generation = uuid4()
            self.channel.audience_hash = broker.member_audiences.audience_hash([DEVICE])
            self.channel.room_state = {
                "applied": {"audience": "members"},
                "audience_applied": {"generation": str(self.channel.audience_generation),
                                     "hash": self.channel.audience_hash, "workspace_id": TEAM,
                                     "channel_id": CHANNEL, "destination_channel_id": ROOM},
            }
            self.assertEqual(self.delete().status, "succeeded")
        self.authority.assert_called_with({self.user.pk}, TEAM, CHANNEL)

    def test_provider_failure_missing_or_mismatched_receipt_never_removes_chat(self):
        for failure in (
            SlackApiError("denied", {"error": "cant_delete_message"}),
            SlackApiError("unknown", {"error": "message_not_found"}), TimeoutError(), broker.BudgetDeferred(10),
            {"ok": True, "channel": CHANNEL, "ts": ROOT}, {"ok": True, "channel": "COTHER", "ts": TS},
            {"ok": True}, {"ok": False}, None,
        ):
            self.key = uuid4()
            self.client.chat_delete.side_effect = [failure]
            with self.subTest(failure=failure), self.assertRaises(broker.SlackDeletionError):
                self.delete()
        self.save.assert_not_called()
        self.finish.assert_not_called()
        self.enqueue.assert_not_called()


class SlackDeleteEchoTests(SimpleTestCase):
    def setUp(self):
        from integrations.services.community_bridge import store
        from integrations.services.message_sync import delivery

        self.row = broker.CommunityBridgeDelivery(
            pk=81, channel_id=7, source_platform="slack", target_platform="buzz",
            source_channel_id=CHANNEL, source_message_id=TS, target_channel_id=ROOM,
            delivery_type="delete", payload={"source_author_id": ""},
        )
        query = self.enterContext(patch.object(delivery.CommunityBridgeDelivery, "objects"))
        query.select_for_update.return_value.get.return_value = self.row
        self.links = self.enterContext(patch.object(delivery.CommunityBridgeMessageLink.objects, "filter"))
        self.direct = self.links.return_value.only.return_value.first
        self.direct.return_value = None
        self.reverse = self.links.return_value.exists
        self.reverse.return_value = False
        self.complete = self.enterContext(patch.object(store, "complete_delivery"))
        self.settle = lambda: delivery.supersede_stale_mutation.__wrapped__(self.row.pk)

    def test_sparse_slack_callback_for_deleted_native_post_is_settled_without_a_reverse_write(self):
        self.assertFalse(self.settle())
        self.complete.assert_not_called()
        self.reverse.return_value = True
        self.assertTrue(self.settle())
        self.links.assert_called_with(
            channel_id=7, source_platform="buzz", destination_platform="slack",
            source_channel_id=ROOM, destination_channel_id=CHANNEL,
            destination_message_id=TS, destination_deleted_at__isnull=False,
        )
        self.complete.assert_called_once_with(delivery_id=self.row.pk)
        self.links.return_value.update.assert_not_called()

    def test_source_ack_does_not_suppress_delivery_before_chat_removal(self):
        mirror = SimpleNamespace(destination_channel_id=ROOM, source_deleted_at=timezone.now(),
                                 destination_deleted_at=None)
        self.direct.return_value = mirror
        self.reverse.return_value = True
        self.assertFalse(self.settle())
        self.links.assert_called_once_with(
            channel_id=7, source_platform="slack", destination_platform="buzz",
            source_channel_id=CHANNEL, source_message_id=TS,
        )
        self.reverse.assert_not_called()
        self.complete.assert_not_called()
        mirror.destination_deleted_at = timezone.now()
        self.assertTrue(self.settle())
        self.complete.assert_called_once_with(delivery_id=self.row.pk)
        mirror.destination_channel_id = "another-room"
        self.assertFalse(self.settle())

    def test_frozen_commands_and_explicit_duplicate_repairs_keep_their_own_target(self):
        for payload in (
            {"metadata": {"destination_message_id_override": EVENT}},
            {"_buzz_envelope_v1": {"target_message_id": EVENT}},
            {"_members_delivery_v1": {"wire": {"target_message_id": EVENT}}},
        ):
            self.row.payload = payload
            self.assertFalse(self.settle())
        self.row.payload = {}
        self.row.canonical_envelope = {"target_message_id": EVENT}
        self.assertFalse(self.settle())
        self.links.assert_not_called()
        self.complete.assert_not_called()
