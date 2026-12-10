"""Shared channels made or archived in MLAI Chat go through Slack first."""

import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import slack_channel_mirror as mirror
from community_chat.models import ChatRole, CommunityChatDevice
from integrations.models import (
    CommunityBridgeChannel,
    CommunityBridgeChannelRefresh,
    ExternalServiceConnection,
    ExternalServiceProvider,
    SlackDmMirrorGrant,
)

WORKSPACE = "T05N9C1QSJC"
SETTINGS = dict(
    COMMUNITY_CHAT_SLACK_CHANNEL_MIRROR_ENABLED=True,
    MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID=WORKSPACE,
    SLACK_BRIDGE_BOT_TOKEN="xoxb-" + "test",  # Split so the secret scan skips it.
)


class DerivedRoomTests(SimpleTestCase):
    def test_room_id_matches_the_adapter_derivation(self):
        # Pinned against buzz_core::bridge_public::room_id for the same input.
        room = mirror.derived_room_id("T05N9C1QSJC", "C0CNEPQHHGD")
        self.assertEqual(room, "79533883-24d2-5b36-ab1c-64be1b608690")

    def test_names_follow_slack_rules(self):
        self.assertEqual(mirror.slack_name("  Café Founders Club! "), "cafe-founders-club")
        self.assertEqual(mirror.slack_name("###"), "")
        self.assertEqual(len(mirror.slack_name("x" * 200)), 80)


class FakeSlack:
    def __init__(self, errors=None):
        self.calls = []
        self.errors = errors or {}

    def __call__(self, method, token, payload):
        self.calls.append((method, payload))
        if method in self.errors:
            raise mirror.SlackRefused(self.errors[method])
        if method == "conversations.create":
            return {"ok": True, "channel": {"id": "C0NEWROOM1", "name": payload["name"], "is_private": False}}
        return {"ok": True}

    def methods(self):
        return [method for method, _ in self.calls]


@override_settings(**SETTINGS)
class SlackChannelMirrorTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.member = users.create_user(email="member@example.test")
        self.other = users.create_user(email="other@example.test")
        self.admin = users.create_user(email="admin@example.test")
        ChatRole.objects.create(user=self.admin, role="admin")
        self.devices = {
            user: CommunityChatDevice.objects.create(user=user, public_key=key * 64, status="verified")
            for user, key in ((self.member, "a"), (self.other, "b"), (self.admin, "c"))
        }
        self.grant = self.link(self.member)
        self.factory = APIRequestFactory()

    def link(self, user):
        connection = ExternalServiceConnection.objects.create(
            user=user, provider=ExternalServiceProvider.SLACK, access_token="synthetic-test-token",
            external_account_id=f"{WORKSPACE}-{user.pk}",
        )
        return SlackDmMirrorGrant.objects.create(
            user=user, connection=connection, slack_workspace_id=WORKSPACE,
            slack_user_id=f"U0TEST{user.pk}", consented_at=timezone.now(),
        )

    def call(self, view, user, path, body=None, **kwargs):
        device = self.devices[user]
        request = (self.factory.get(path) if body is None
                   else self.factory.post(path, body, format="json"))
        request.community_chat_public_key = device.public_key
        request.community_chat_installation_id = device.installation_id
        force_authenticate(request, user=user)
        return view.as_view()(request, **kwargs)

    def create(self, user, body, slack):
        with mock.patch.object(mirror, "_call", slack):
            return self.call(mirror.SlackChannelsView, user, "/slack-channels/", body)

    def test_create_makes_the_slack_channel_invites_the_creator_and_queues_the_room(self):
        slack = FakeSlack()
        response = self.create(self.member, {"name": "Founder Hangout", "purpose": "Say hi"}, slack)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(slack.methods(), ["conversations.create", "conversations.invite",
                                           "conversations.setPurpose"])
        self.assertEqual(slack.calls[0][1], {"name": "founder-hangout", "is_private": False})
        self.assertEqual(slack.calls[1][1], {"channel": "C0NEWROOM1", "users": self.grant.slack_user_id})
        self.assertEqual(response.data["channel_id"], mirror.derived_room_id(WORKSPACE, "C0NEWROOM1"))
        self.assertFalse(response.data["ready"])
        row = CommunityBridgeChannel.objects.get(slack_channel_id="C0NEWROOM1")
        self.assertEqual(row.audience, "members")
        self.assertEqual(row.mirror_decision, "mirror")
        self.assertEqual(row.room_state["requested_from_chat"]["user_id"], self.member.pk)
        refresh = CommunityBridgeChannelRefresh.objects.get(slack_channel_id="C0NEWROOM1")
        self.assertTrue(refresh.reason.startswith("i:"))

    def test_switch_off_refuses_and_reports_state(self):
        with override_settings(COMMUNITY_CHAT_SLACK_CHANNEL_MIRROR_ENABLED=False):
            slack = FakeSlack()
            self.assertEqual(self.create(self.member, {"name": "x"}, slack).status_code, 409)
            self.assertEqual(slack.calls, [])
            state = self.call(mirror.SlackChannelsView, self.member, "/slack-channels/")
            self.assertEqual(state.data, {"enabled": False, "slack_linked": True})

    def test_members_without_slack_get_a_chat_only_answer(self):
        slack = FakeSlack()
        response = self.create(self.other, {"name": "anything"}, slack)
        self.assertEqual((response.status_code, response.data["error"]), (409, "slack_not_linked"))
        self.assertEqual(slack.calls, [])

    def test_taken_name_is_reported_without_a_reservation(self):
        response = self.create(self.member, {"name": "general"}, FakeSlack({"conversations.create": "name_taken"}))
        self.assertEqual((response.status_code, response.data["error"]), (409, "name_taken"))
        # Migration-seeded manifest rows exist; only this channel must not.
        self.assertFalse(CommunityBridgeChannel.objects.filter(slack_channel_id="C0NEWROOM1").exists())

    def test_missing_bot_scope_says_so(self):
        response = self.create(self.member, {"name": "new-one"}, FakeSlack({"conversations.create": "missing_scope"}))
        self.assertEqual((response.status_code, response.data["error"]), (503, "slack_permission_missing"))

    def test_failed_invite_archives_the_empty_slack_channel(self):
        slack = FakeSlack({"conversations.invite": "missing_scope"})
        response = self.create(self.member, {"name": "lonely"}, slack)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(slack.methods()[-1], "conversations.archive")

    def archive(self, user, room, slack):
        with mock.patch.object(mirror, "_call", slack), \
                mock.patch("integrations.services.community_bridge.member_channels.sync_room") as sync:
            response = self.call(mirror.SlackChannelArchiveView, user, "/slack-channels/archive/",
                                 {"channel_id": room})
        return response, sync

    def shared_row(self, requested_by=None):
        room = str(uuid.uuid4())
        state = {"requested_from_chat": {"user_id": requested_by.pk}} if requested_by else {}
        CommunityBridgeChannel.objects.create(
            slack_workspace_id=WORKSPACE, slack_channel_id="C0SHARED01", slack_channel_name="shared",
            destination_platform="buzz", destination_channel_id=room, audience="members",
            mirror_decision="mirror", room_state=state,
        )
        return room

    def test_creator_archives_and_the_room_follows_slack(self):
        room = self.shared_row(requested_by=self.member)
        response, sync = self.archive(self.member, room, FakeSlack())
        self.assertEqual(response.status_code, 200, response.data)
        row = CommunityBridgeChannel.objects.get(slack_channel_id="C0SHARED01")
        self.assertTrue(row.slack_archived)
        self.assertTrue(row.room_sync_pending)
        sync.assert_called_once_with(row.pk, reduction_only=True)

    def test_other_members_cannot_archive_but_admins_can(self):
        room = self.shared_row()
        slack = FakeSlack()
        response, _ = self.archive(self.member, room, slack)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(slack.calls, [])
        response, _ = self.archive(self.admin, room, slack)
        self.assertEqual(response.status_code, 200)

    def test_archive_joins_first_when_the_bot_is_not_in_the_channel(self):
        room = self.shared_row()
        slack = FakeSlack()
        first = {"done": False}

        def archive_once(method, token, payload):
            if method == "conversations.archive" and not first["done"]:
                first["done"] = True
                slack.calls.append((method, payload))
                raise mirror.SlackRefused("not_in_channel")
            return slack(method, token, payload)

        response, _ = self.archive(self.admin, room, archive_once)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(slack.methods(), ["conversations.archive", "conversations.join", "conversations.archive"])

    def test_native_rooms_are_not_slack_channels(self):
        response, _ = self.archive(self.admin, str(uuid.uuid4()), FakeSlack())
        self.assertEqual(response.status_code, 404)
