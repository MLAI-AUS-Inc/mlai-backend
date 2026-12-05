from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory
import requests

from agent_runtime.native_crypto import public_key, signing_key
from community_chat.models import CommunityChatDevice
from integrations.models import CommunityBridgeChannel, CommunityBridgeMessageLink
from roo.models import Ledger, PointsRequest, PointsRequestDelivery
from roo.native_points_requests import RooRelay, deliver_ready, handle_event
from roo.points_request_workflow import ROO_POINTS_CHANNEL_ID, approve_locked_request
from roo.views import PointsRequestViewSet


@override_settings(
    ROO_POINTS_LEVEL_UP_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="roo-points-test",
)
class NativePointsRequestTests(TestCase):
    def setUp(self):
        self.member = get_user_model().objects.create_user(email="javelin@example.test", first_name="Javelin")
        self.admin = get_user_model().objects.create_superuser(email="alan@example.test", password="unused")
        self.relay_key = signing_key("12" * 32)
        self.member_key = public_key(signing_key("13" * 32))
        self.admin_key = public_key(signing_key("14" * 32))
        for user, key in [(self.member, self.member_key), (self.admin, self.admin_key)]:
            CommunityChatDevice.objects.create(
                user=user, public_key=key, status="verified",
                verified_at=timezone.now() - timedelta(minutes=5),
            )
        self.relay = SimpleNamespace(key=self.relay_key, pubkey=public_key(self.relay_key), publish=Mock())

    def event(self, author, event_id, kind, content, tags, *, include_channel=True):
        channel_tags = [["h", str(ROO_POINTS_CHANNEL_ID)]] if include_channel else []
        return dict(
            id=event_id, pubkey=author, kind=kind, content=content,
            tags=[*channel_tags, *tags],
            created_at=int(timezone.now().timestamp()),
        )

    def test_relay_http_query_uses_an_array_of_filters(self):
        relay = RooRelay("12" * 32)
        relay.post = Mock(return_value=[])
        self.assertEqual(relay.query(ROO_POINTS_CHANNEL_ID, [9], limit=200), [])
        relay.post.assert_called_once_with(
            "/query", [{"#h": [str(ROO_POINTS_CHANNEL_ID)], "kinds": [9], "limit": 200}],
        )

    def test_approval_creates_distinct_thread_and_repost_with_durable_native_ids(self):
        source = self.event(self.member_key, "ab" * 32, 9, "@Roo give me 30 points for volunteering",
                            [["p", self.relay.pubkey]])
        handle_event(self.relay, source)
        handle_event(self.relay, source)
        deliver_ready(self.relay)
        row = PointsRequest.objects.get()
        target = ["e", row.native_summary_id]
        invalid_reactions = [
            self.event(self.member_key, "ac" * 32, 7, "✅", [target], include_channel=False),
            self.event(self.admin_key, "ae" * 32, 7, "✅", [
                ["h", "11111111-1111-4111-8111-111111111111"], target,
            ], include_channel=False),
            self.event(self.admin_key, "af" * 32, 7, "✅", [["e", source["id"]]], include_channel=False),
        ]
        for reaction in invalid_reactions:
            handle_event(self.relay, reaction)
            self.assertFalse(Ledger.objects.exists())

        reaction = self.event(self.admin_key, "ad" * 32, 7, "✔️", [target], include_channel=False)
        handle_event(self.relay, reaction)
        handle_event(self.relay, reaction)
        row.refresh_from_db()
        self.assertEqual(row.status, "approved")
        self.assertEqual(Ledger.objects.filter(reference_type="POINTS_REQUEST").count(), 1)
        celebration = row.deliveries.get(stage="celebration")
        self.assertEqual((celebration.transition["from"], celebration.transition["to"]), (0, 2))

        deliver_ready(self.relay)
        self.assertEqual(self.relay.publish.call_count, 4)
        events = [call.args[1] for call in self.relay.publish.call_args_list]
        self.assertIn("Points request approved", events[1]["content"])
        self.assertEqual(events[2]["content"], events[3]["content"])
        self.assertIn("@Javelin", events[2]["content"])
        self.assertIn(["p", self.member_key], events[3]["tags"])
        self.assertIn(["e", source["id"], "", "reply"], events[2]["tags"])
        self.assertFalse(any(tag[0] == "e" for tag in events[3]["tags"]))
        self.assertNotEqual(events[2]["id"], events[3]["id"])

    def test_worker_reuses_signed_event_after_lost_response(self):
        source = self.event(self.member_key, "ab" * 32, 9, "@Roo give me 1 point for helping",
                            [["p", self.relay.pubkey]])
        handle_event(self.relay, source)
        self.relay.publish.side_effect = requests.Timeout()
        deliver_ready(self.relay)
        delivery = PointsRequestDelivery.objects.get()
        original = delivery.signed_event
        self.assertIsNone(delivery.delivered_at)
        PointsRequestDelivery.objects.filter(pk=delivery.pk).update(available_at=timezone.now())
        self.relay.publish.side_effect = None
        deliver_ready(self.relay)
        self.assertEqual(self.relay.publish.call_args.args[1], original)
        delivery.refresh_from_db()
        self.assertIsNotNone(delivery.delivered_at)


    @override_settings(COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TLOCAL",
                       COMMUNITY_CHAT_ROO_SLACK_USER_ID="UROO")
    def test_bridged_level_up_waits_for_exact_roo_confirmation(self):
        channel = CommunityBridgeChannel.objects.create(
            slack_workspace_id="TLOCAL", slack_channel_id="CLOCAL",
            destination_platform="buzz", audience="community", mirror_decision="mirror",
            destination_channel_id="11111111-1111-4111-8111-111111111111",
        )
        with transaction.atomic():
            row = PointsRequest.objects.create(
                requester_slack_id="UONE", target_slack_id="UONE",
                slack_channel_id="CLOCAL", slack_thread_ts="100.1",
                points=30, reason="Volunteering",
            )
            approve_locked_request(row, self.member, admin_slack_id="UADMIN")

        deliver_ready(self.relay)
        self.relay.publish.assert_not_called()
        row.deliveries.filter(stage="celebration").update(external_confirmation_id="101.2")
        bridged = CommunityBridgeMessageLink.objects.create(
            channel=channel, source_platform="slack", source_channel_id="CLOCAL",
            source_author_id="UROO", source_message_id="101.2", source_parent_message_id="100.1",
            destination_platform="buzz", destination_channel_id=channel.destination_channel_id,
            destination_message_id="01" * 32, destination_parent_message_id="02" * 32,
        )
        row.deliveries.update(available_at=timezone.now())
        deliver_ready(self.relay)
        self.assertEqual(self.relay.publish.call_count, 2)
        _, original = self.relay.publish.call_args_list[0].args
        self.assertIn(["e", "02" * 32, "", "reply"], original["tags"])
        self.assertGreater(original["created_at"], int(bridged.created_at.timestamp()))

        with transaction.atomic():
            unchanged = PointsRequest.objects.create(
                native_channel_id=ROO_POINTS_CHANNEL_ID, native_root_id="03" * 32,
                native_recipient=self.member, requester_slack_id="", target_slack_id="",
                points=1, reason="Helping",
            )
            approve_locked_request(unchanged, self.member, admin=self.admin)
        self.assertEqual(list(unchanged.deliveries.values_list("stage", flat=True)), ["confirmation"])

    @override_settings(COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TLOCAL",
                       COMMUNITY_CHAT_ROO_SLACK_USER_ID="UROO",
                       ROO_API_KEY="test-roo", INTERNAL_API_KEY="test-internal")
    def test_committed_slack_award_reclaims_confirmation_and_delivers_both_celebrations(self):
        channel = CommunityBridgeChannel.objects.create(
            slack_workspace_id="TLOCAL", slack_channel_id="CLOCAL",
            destination_platform="buzz", audience="community", mirror_decision="mirror",
            destination_channel_id="11111111-1111-4111-8111-111111111111",
        )
        with transaction.atomic():
            request = PointsRequest.objects.create(
                requester_slack_id="UONE", target_slack_id="UONE",
                slack_channel_id="CLOCAL", slack_thread_ts="100.1",
                slack_summary_message_ts="100.2", points=30, reason="Volunteering",
            )
            approve_locked_request(request, self.member, admin_slack_id="UADMIN", recover_slack=True)
        claim = PointsRequestViewSet.as_view({"post": "claim_slack_confirmation"})
        factory = APIRequestFactory()

        def take(key="test-roo"):
            return claim(factory.post("/claim/", HTTP_X_API_KEY=key))

        self.assertEqual(take("test-internal").status_code, 403)
        first = take()
        self.assertEqual(first.data["request_id"], request.pk)
        self.assertEqual(first.data["attempt"], 1)
        self.assertEqual(take().status_code, 204)
        self.relay.publish.assert_not_called()

        request.deliveries.filter(stage="slack_confirmation").update(available_at=timezone.now())
        second = take()
        self.assertEqual(second.data["attempt"], 2)
        self.assertEqual(second.data["text"], first.data["text"])
        CommunityBridgeMessageLink.objects.create(
            channel=channel, source_platform="slack", source_channel_id="CLOCAL",
            source_author_id="UROO", source_message_id="101.2", source_parent_message_id="100.1",
            destination_platform="buzz", destination_channel_id=channel.destination_channel_id,
            destination_message_id="01" * 32, destination_parent_message_id="02" * 32,
            source_payload={"text": first.data["text"]},
        )
        request.deliveries.filter(stage="slack_confirmation").update(available_at=timezone.now())
        self.assertEqual(take().data["existing_message_id"], "101.2")
        confirm = PointsRequestViewSet.as_view({"post": "slack_confirmation"})
        receipt = {"message_id": "101.2", "channel_id": "CLOCAL"}
        self.assertEqual(
            confirm(factory.post("/receipt/", receipt, HTTP_X_API_KEY="test-roo"), pk=request.pk).status_code,
            204,
        )
        self.assertIsNotNone(request.deliveries.get(stage="slack_confirmation").delivered_at)
        self.assertEqual(take().status_code, 204)
        deliver_ready(self.relay)
        self.assertEqual(self.relay.publish.call_count, 2)
        (original, reply), (destination, repost) = [call.args for call in self.relay.publish.call_args_list]
        self.assertEqual(str(original), channel.destination_channel_id)
        self.assertEqual(destination, ROO_POINTS_CHANNEL_ID)
        self.assertEqual(reply["content"], repost["content"])
        self.assertIn(["e", "02" * 32, "", "reply"], reply["tags"])
        self.assertFalse(any(tag[0] == "e" for tag in repost["tags"]))
        self.assertEqual(Ledger.objects.filter(reference_type="POINTS_REQUEST").count(), 1)


@override_settings(
    COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TLOCAL", COMMUNITY_CHAT_ROO_SLACK_USER_ID="UROO",
    MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID="TLOCAL", SLACK_BRIDGE_BOT_USER_ID="UBRIDGE",
    MESSAGE_SYNC_SLACK_APP_ID="ABOT", MESSAGE_SYNC_SLACK_USER_APP_ID="AMEMBER",
    POINTS_BOOTSTRAP_ADMIN_SLACK_IDS=[], ROO_POINTS_LEVEL_UP_ENABLED=False,
)
class MirroredPointsReactionTests(TestCase):
    def setUp(self):
        from roo.models import PointsAdmin

        self.channel = CommunityBridgeChannel.objects.create(
            slack_workspace_id="TLOCAL", slack_channel_id="CLOCAL", destination_platform="buzz",
            destination_channel_id=str(ROO_POINTS_CHANNEL_ID), audience="community", slack_seen_at=timezone.now(),
        )
        users = get_user_model().objects
        self.recipient = users.create_user(email="member@example.test", slack_id="UMEMBER")
        self.admin = users.create_user(email="admin@example.test", slack_id="UADMIN")
        self.grant = PointsAdmin.objects.create(slack_user_id="UADMIN", role="portfolio_lead")
        self.device = CommunityChatDevice.objects.create(
            user=self.admin, public_key="ab" * 32, status="verified", verified_at=timezone.now() - timedelta(days=1),
        )
        self.summary = "ac" * 32
        self.ts = "1234567890.000002"

    def map_summary(self, origin, author):
        slack = origin == "slack"
        return CommunityBridgeMessageLink.objects.create(
            channel=self.channel, source_author_id=author, source_platform=origin,
            source_channel_id="CLOCAL" if slack else self.channel.destination_channel_id,
            source_message_id=self.ts if slack else self.summary,
            destination_platform="buzz" if slack else "slack",
            destination_channel_id=self.channel.destination_channel_id if slack else "CLOCAL",
            destination_message_id=self.summary if slack else self.ts,
        )

    def chat_tick(self, event_id, *, target=None, emoji="✅"):
        from integrations.services.community_bridge.store import complete_create_delivery, ingest_inbound_event

        room = self.channel.destination_channel_id
        parent = target or self.summary
        key = self.device.public_key
        receipt = ingest_inbound_event(source_platform="buzz", receipt_key=f"reaction_add:{event_id}",
            event_type="reaction_add", source_channel_id=room,
            normalized_event={"delivery_type": "reaction_add", "source_message_id": event_id,
                "source_author_id": key, "source_parent_message_id": parent, "text": emoji},
            raw_payload={"kind": 7, "event_id": event_id, "created_at": int(timezone.now().timestamp()),
                         "pubkey": key, "tags": [["e", parent]]})
        if receipt["status"] != "duplicate":
            complete_create_delivery(delivery_id=receipt["delivery_id"], destination_channel_id="CLOCAL",
                                     destination_message_id=f"r:{event_id}", destination_parent_message_id=self.ts)

    def test_slack_request_chat_approval_uses_original_signer_and_posts_one_confirmation(self):
        self.channel.destination_channel_id = "22222222-1111-4111-8111-111111111111"
        self.channel.save(update_fields=["destination_channel_id"])
        row = PointsRequest.objects.create(requester_slack_id="UMEMBER", target_slack_id="UMEMBER",
            slack_channel_id="CLOCAL", slack_thread_ts="1234567890.000001", slack_summary_message_ts=self.ts,
            points=6, reason="Volunteering")
        link = self.map_summary("slack", "UOTHER")
        self.chat_tick("01" * 32)  # Non-Roo source.
        link.source_author_id = "UROO"
        link.save(update_fields=["source_author_id"])
        self.chat_tick("02" * 32, emoji="🎉")
        self.chat_tick("03" * 32, target="04" * 32)
        self.grant.role = "partner"
        self.grant.save()
        self.chat_tick("05" * 32)
        self.grant.role = "committee"
        self.grant.is_active = False
        self.grant.save()
        self.chat_tick("06" * 32)
        self.assertFalse(Ledger.objects.exists())

        self.grant.is_active = True
        self.grant.save()
        self.chat_tick("07" * 32, emoji="✔")
        self.chat_tick("07" * 32, emoji="✔")
        self.chat_tick("08" * 32)
        row.refresh_from_db()
        self.assertEqual((row.status, row.approved_by_slack_id), ("approved", "UADMIN"))
        self.assertEqual((row.ledger_entry.delta, row.ledger_entry.user_id), (6, self.recipient.pk))
        self.assertEqual(Ledger.objects.count(), 1)
        job = row.deliveries.get(stage="slack_confirmation")
        self.assertIn("<@UADMIN>", job.content)
        self.assertTrue(job.transition["notify_recipient"])

    def slack_tick(self, event_id, *, signed):
        from contextlib import nullcontext
        from integrations.services.community_bridge import community_source
        from integrations.services.community_bridge.store import complete_create_delivery, ingest_slack_event

        payload = {"team_id": "TLOCAL", "api_app_id": "AMEMBER", "event_id": event_id, "event": {
            "type": "reaction_added", "user": "UADMIN", "reaction": "heavy_check_mark",
            "item": {"type": "message", "channel": "CLOCAL", "ts": self.ts},
        }}
        scope = community_source.authenticated_callback(payload, app_id="AMEMBER", received_at=timezone.now())
        # The reader fence is a separate service. Exercise signature context,
        # intake normalization, message mapping and real completion here.
        with scope if signed else nullcontext(), patch.object(community_source, "retirement_policy", return_value=None):
            result = ingest_slack_event(payload)
        if result["status"] != "duplicate":
            complete_create_delivery(delivery_id=result["delivery_id"], destination_message_id=event_id,
                                     destination_channel_id=str(ROO_POINTS_CHANNEL_ID),
                                     destination_parent_message_id=self.summary)

    def test_native_request_slack_approval_requires_live_event_and_current_account_grant(self):
        row = PointsRequest.objects.create(native_channel_id=ROO_POINTS_CHANNEL_ID, native_root_id="11" * 32,
            native_summary_id=self.summary, native_recipient=self.recipient, points=8, reason="Mentoring")
        self.map_summary("buzz", "cd" * 32)
        # This admin joined from Chat before they connected their Slack account.
        self.grant.user = self.admin
        self.grant.slack_user_id = f"account:{self.admin.community_chat_profile_id}"
        self.grant.save()
        self.slack_tick("sync:reaction:one", signed=False)
        self.assertFalse(Ledger.objects.exists())
        self.slack_tick("EvFIRST", signed=True)
        self.slack_tick("EvSECOND", signed=True)
        row.refresh_from_db()
        self.assertEqual((row.status, row.approved_by_slack_id), ("approved", "UADMIN"))
        self.assertEqual((row.ledger_entry.delta, row.ledger_entry.user_id), (8, self.recipient.pk))
        self.assertEqual(Ledger.objects.count(), 1)
        self.assertEqual(row.deliveries.get(stage="confirmation").parent_id, row.native_root_id)

    def test_account_only_points_admin_can_approve_and_revoked_device_cannot(self):
        row = PointsRequest.objects.create(requester_slack_id="UMEMBER", target_slack_id="UMEMBER",
            slack_channel_id="CLOCAL", slack_summary_message_ts=self.ts, points=3, reason="Helping")
        self.map_summary("slack", "UROO")
        self.admin.slack_id = None
        self.admin.save(update_fields=["slack_id"])
        self.grant.user = self.admin
        self.grant.slack_user_id = f"account:{self.admin.community_chat_profile_id}"
        self.grant.save()
        self.device.revoked_at = timezone.now()
        self.device.save(update_fields=["revoked_at"])
        self.chat_tick("10" * 32)
        self.assertFalse(Ledger.objects.exists())
        self.device = CommunityChatDevice.objects.create(user=self.admin, public_key="bb" * 32, status="verified",
            verified_at=timezone.now() - timedelta(minutes=10))
        self.chat_tick("12" * 32)
        row.refresh_from_db()
        self.assertEqual(row.approved_by_slack_id, self.grant.slack_user_id)
        self.assertIn("a Points Admin in MLAI Chat", row.deliveries.get(stage="slack_confirmation").content)
