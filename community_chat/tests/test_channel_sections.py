"""Shared sidebar sections: admin-only writes, per-member reads, no leaks."""

import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat.channel_section_models import ChannelSectionOverride
from community_chat.channel_sections import ChannelSectionsView
from community_chat.models import ChatRole, CommunityChatDevice
from integrations.models import (
    ExternalServiceConnection,
    ExternalServiceProvider,
    SlackDmMirrorConversation,
    SlackDmMirrorGrant,
)
from integrations.services.slack_chat_catalog import CATALOG_KEY


class ChannelSectionsTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.member = users.create_user(email="member@example.test")
        self.admin = users.create_user(email="admin@example.test")
        ChatRole.objects.create(user=self.admin, role="admin")
        self.devices = {
            self.member: CommunityChatDevice.objects.create(
                user=self.member, public_key="a" * 64, status="verified"
            ),
            self.admin: CommunityChatDevice.objects.create(
                user=self.admin, public_key="b" * 64, status="verified"
            ),
        }
        self.factory = APIRequestFactory()

    def call(self, user, body=None, *, public_key=None):
        device = self.devices[user]
        request = (
            self.factory.get("/channel-sections/")
            if body is None
            else self.factory.post("/channel-sections/", body, format="json")
        )
        request.community_chat_public_key = public_key or device.public_key
        request.community_chat_installation_id = device.installation_id
        force_authenticate(request, user=user)
        return ChannelSectionsView.as_view()(request)

    def mirror(self, user, source, kind, workspace="TMLAI"):
        connection = ExternalServiceConnection.objects.create(
            user=user,
            provider=ExternalServiceProvider.SLACK,
            access_token="synthetic-test-token",
            external_account_id=f"{workspace}-{user.pk}",
            provider_metadata={CATALOG_KEY: {source: {"kind": kind}}},
        )
        grant = SlackDmMirrorGrant.objects.create(
            user=user,
            connection=connection,
            slack_workspace_id=workspace,
            slack_user_id=f"U{user.pk}",
            consented_at=timezone.now(),
        )
        return SlackDmMirrorConversation.objects.create(
            grant=grant,
            slack_workspace_id=workspace,
            slack_conversation_id=source,
            status="live",
            mlai_channel_id=uuid.uuid4(),
        )

    def test_admin_moves_a_shared_room_and_every_member_reads_it(self):
        channel = str(uuid.uuid4())
        response = self.call(self.admin, {"channel_id": channel, "section": "event"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["sections"], {channel: "event"})
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(self.call(self.member).data["sections"], {channel: "event"})

        # Moving again replaces the choice instead of adding a second row.
        self.call(self.admin, {"channel_id": channel, "section": "project"})
        self.assertEqual(self.call(self.member).data["sections"], {channel: "project"})
        override = ChannelSectionOverride.objects.get()
        self.assertEqual(override.channel_key, f"relay:{channel}")
        self.assertEqual(override.moved_by, self.admin)

    def test_members_and_unverified_devices_cannot_move(self):
        body = {"channel_id": str(uuid.uuid4()), "section": "event"}
        self.assertEqual(self.call(self.member, body).status_code, 403)
        # An admin account on a key that is not its own verified device.
        self.assertEqual(
            self.call(self.admin, body, public_key="c" * 64).status_code, 403
        )
        self.assertFalse(ChannelSectionOverride.objects.exists())

    def test_rejects_unknown_sections_and_ids(self):
        for body in (
            {"channel_id": "not-a-uuid", "section": "event"},
            {"channel_id": str(uuid.uuid4()), "section": "starred"},
            {"channel_id": str(uuid.uuid4())},
            ["event"],
        ):
            self.assertEqual(self.call(self.admin, body).status_code, 400)
        self.assertFalse(ChannelSectionOverride.objects.exists())

    def test_private_slack_channel_moves_for_every_members_own_mirror(self):
        admin_room = self.mirror(self.admin, "GEVENT", "private_channel")
        member_room = self.mirror(self.member, "GEVENT", "private_channel")
        outsider = get_user_model().objects.create_user(email="other@example.test")
        self.devices[outsider] = CommunityChatDevice.objects.create(
            user=outsider, public_key="d" * 64, status="verified"
        )

        response = self.call(
            self.admin,
            {"channel_id": str(admin_room.mlai_channel_id), "section": "event"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["sections"], {str(admin_room.mlai_channel_id): "event"}
        )
        self.assertEqual(
            self.call(self.member).data["sections"],
            {str(member_room.mlai_channel_id): "event"},
        )
        # Someone who is not in that Slack channel learns nothing about it.
        self.assertEqual(self.call(outsider).data["sections"], {})
        self.assertEqual(
            ChannelSectionOverride.objects.get().channel_key, "slack:TMLAI:GEVENT"
        )

    def test_private_slack_channel_cannot_go_under_a_public_heading(self):
        room = self.mirror(self.admin, "GEVENT", "private_channel")
        for section in ("popular", "specialised"):
            response = self.call(
                self.admin,
                {"channel_id": str(room.mlai_channel_id), "section": section},
            )
            self.assertEqual(response.status_code, 400)

    def test_direct_messages_and_group_chats_cannot_move(self):
        for source, kind in (("DONE", "im"), ("GGROUP", "mpim")):
            room = self.mirror(self.admin, source, kind, workspace=f"T{source}")
            response = self.call(
                self.admin,
                {"channel_id": str(room.mlai_channel_id), "section": "event"},
            )
            self.assertEqual(response.status_code, 400)
        self.assertFalse(ChannelSectionOverride.objects.exists())
