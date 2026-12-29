"""Account, relay and bridge contracts with storage and network disabled."""

from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import message_deletion as api, permission_views, permissions
from community_chat.throttles import CommunityChatScopedThrottle
from core.models import User
from integrations.services.community_bridge import community_delivery, member_delivery, moderation, store
from integrations.services.community_bridge.deletion import SlackDeletionError, SlackDeletionResult
from integrations.services.message_sync import delivery
from roo.models import PointsAdmin

PATH = "/api/v1/community-chat/messages/moderate-delete/"
EVENT, KEY = "ab" * 32, "12" * 32
ROOM = "12345678-0000-4000-8000-123456789abc"
INSTALL = uuid4()


@override_settings(COMMUNITY_CHAT_ROLE_SERVICE_TOKEN="synthetic-role-service-" + "r" * 32)
class MessageDeletionTests(SimpleTestCase):
    def setUp(self):
        self.user = User(pk=17, is_active=True)
        self.factory = APIRequestFactory()
        self.payload = {"channel_id": ROOM, "buzz_event_id": EVENT, "idempotency_key": str(uuid4())}
        self.channel = api.CommunityBridgeChannel(
            pk=4, slack_channel_id="CTEST", slack_workspace_id="TTEST", audience="community",
            destination_platform="buzz", destination_channel_id=ROOM,
        )
        self.link = api.CommunityBridgeMessageLink(
            pk=10, channel=self.channel, source_platform="slack", source_channel_id="CTEST",
            source_message_id="172323.0045", source_author_id="UOTHER", destination_platform="buzz",
            destination_channel_id=ROOM, destination_message_id=EVENT,
        )
        self.mock(CommunityChatScopedThrottle, "allow_request", return_value=True)
        self.verified = self.mock(api, "has_verified_installation", return_value=True)
        self.grant = self.mock(api, "can_delete_channel_messages", return_value=True)
        self.mock(api, "verified_device_user", return_value=self.user)
        self.mock(permission_views, "device_chat_role", return_value="member")
        self.mock(permission_views, "device_protection_role", return_value="member")
        self.private = self.mock(api.SlackDmMirrorConversation, "objects").filter.return_value.exists
        self.private.return_value = False
        self.rooms = self.mock(api.CommunityBridgeChannel, "objects").filter
        self.rooms.return_value = [self.channel]
        self.links = self.mock(api.CommunityBridgeMessageLink, "objects").select_related.return_value.filter
        self.links.return_value = [self.link]
        self.creates = self.mock(api.CommunityBridgeDelivery, "objects").filter.return_value.values
        self.creates.return_value = []
        self.check_room = self.mock(api, "_check_room")
        self.delete = self.mock(moderation, "delete_moderated_slack_message",
                                return_value=SlackDeletionResult(22, "succeeded"))
        self.proof = self.mock(moderation, "has_confirmed_slack_deletion", return_value=True)

    def mock(self, obj, field, **kwargs):
        return self.enterContext(patch.object(obj, field, **kwargs))

    def post(self, **overrides):
        request = self.factory.post(PATH, {**self.payload, **overrides}, format="json")
        force_authenticate(request, user=self.user)
        request.community_chat_public_key = KEY
        request.community_chat_installation_id = INSTALL
        return resolve(PATH).func(request)

    def relay(self, origin="slack", token=True, **overrides):
        data = {"include": "message_delete", "channel_id": ROOM, "buzz_event_id": EVENT,
                "origin": origin, **overrides}
        request = self.factory.get("/relay-roles/", data,
                                   HTTP_AUTHORIZATION="Bearer synthetic-role-service-" + "r" * 32 if token else "")
        return permission_views.RelayChatRoleView.as_view()(request, public_key=KEY)

    def test_only_current_roster_or_chat_admin_grants_delete_and_no_other_power(self):
        appointment = self.mock(permissions, "appointed_chat_role", return_value=None)
        roster = self.mock(PointsAdmin, "objects")
        for eligible in (True, False):
            roster.filter.return_value.exists.return_value = eligible
            self.assertEqual(permissions.can_delete_channel_messages(self.user), eligible)
            roster.filter.assert_called_with(user=self.user, is_active=True, role__in=("admin", "committee"))
        appointment.return_value = "moderator"
        self.assertFalse(permissions.can_delete_channel_messages(self.user))
        for role in ("admin", "owner"):
            appointment.return_value = role
            self.assertTrue(permissions.can_delete_channel_messages(self.user))
        self.user.is_active = False
        self.assertFalse(permissions.can_delete_channel_messages(self.user))
        self.assertFalse(permissions.can_delete_channel_messages(None))

    def test_permission_bit_is_independent_of_general_administration_and_bound_to_installation(self):
        self.mock(permission_views, "chat_role", return_value="member")
        self.mock(permission_views, "can_delete_channel_messages", return_value=True)
        verified = self.mock(permission_views, "has_verified_installation")
        for valid in (True, False):
            verified.return_value = valid
            request = self.factory.get("/permissions/")
            request.community_chat_public_key = KEY
            request.community_chat_installation_id = INSTALL
            force_authenticate(request, user=self.user)
            response = permission_views.ChatPermissionsView.as_view()(request)
            self.assertEqual(response.data["can_delete_channel_messages"], valid)
            self.assertFalse(response.data["can_moderate"])
            self.assertFalse(response.data["can_manage_members"])
            self.assertEqual(response.data["role"], "member")
            verified.assert_called_with(self.user, KEY, INSTALL)

    def test_role_and_device_denials_precede_lookup(self):
        self.assertEqual(resolve(PATH).func(self.factory.post(PATH, {})).status_code, 401)
        self.verified.return_value = False
        self.assertEqual(self.post().data["error"], "device_unverified")
        self.verified.assert_called_once_with(self.user, KEY, INSTALL)
        self.verified.return_value = True
        self.grant.return_value = False
        self.assertEqual(self.post().data["error"], "channel_delete_forbidden")
        self.rooms.assert_not_called()
        self.delete.assert_not_called()

    def test_slack_coordinates_and_authority_are_never_caller_fields(self):
        for extra in ({"ts": "172323.0045"}, {"role": "owner"}, {"slack_channel_id": "COTHER"},
                      {"origin": "native"}, {"buzz_event_id": "bad"}, {"channel_id": "bad"},
                      {"idempotency_key": "no"}):
            self.assertEqual(self.post(**extra).status_code, 400)
        self.delete.assert_not_called()

    def test_slack_reply_and_native_post_use_the_server_link(self):
        response = self.post()
        self.assertEqual(response.data, {"status": "succeeded", "request_id": 22, "origin": "slack"})
        self.check_room.assert_called_once_with(self.channel, KEY)
        self.delete.assert_called_once_with(user=self.user, link=self.link, device_public_key=KEY,
                                            idempotency_key=api.UUID(self.payload["idempotency_key"]))
        self.link.source_platform, self.link.destination_platform = "buzz", "slack"
        self.link.source_channel_id, self.link.destination_channel_id = ROOM, "CTEST"
        self.link.source_message_id, self.link.destination_message_id = EVENT, "172323.0045"
        self.assertEqual(self.post().data["origin"], "native")
        self.assertTrue(self.relay("native").data["can_delete_channel_message"])
        self.assertFalse(self.relay("slack").data["can_delete_channel_message"])

    def test_no_ambiguous_private_or_reaction_target(self):
        self.private.return_value = True
        self.assertEqual(self.post().status_code, 409)
        self.private.return_value = False
        self.links.return_value = [self.link, self.link]
        self.assertEqual(self.post().status_code, 409)
        self.links.return_value = [self.link]
        for name, value in (("source_channel_id", "COTHER"), ("source_message_id", "reaction:123"),
                            ("destination_channel_id", str(uuid4())), ("source_payload", ["create"]),
                            ("source_payload", {"delivery_type": "reaction_add"})):
            with patch.object(self.link, name, value):
                self.assertEqual(self.post().status_code, 409)
        self.delete.assert_not_called()

    def test_moved_message_cannot_be_deleted_as_an_unmapped_native_post(self):
        self.rooms.return_value = []
        self.link.source_platform, self.link.destination_platform = "buzz", "slack"
        self.link.source_channel_id, self.link.destination_channel_id = str(uuid4()), "CTEST"
        self.link.source_message_id, self.link.destination_message_id = EVENT, "172323.0045"
        self.assertEqual(self.post().status_code, 409)
        self.assertFalse(self.relay("native").data["can_delete_channel_message"])
        self.delete.assert_not_called()

    def test_absent_link_is_not_evidence_of_a_chat_only_message(self):
        self.links.return_value = []
        marker = {"version": 1, "mapping": member_delivery._identity(self.channel)}
        row = {"payload": {community_delivery.ENQUEUE: marker}, "status": "processing", "target_channel_id": "CTEST"}
        self.assertEqual(self.post().data["error"], "slack_mirror_pending")
        self.creates.return_value = [row]
        self.assertFalse(self.relay("native").data["can_delete_channel_message"])
        row["status"] = "dead"
        row["payload"][community_delivery.MEMBER_STAMP] = {"attempted": True}
        self.assertEqual(self.post().status_code, 409)
        del row["payload"][community_delivery.MEMBER_STAMP]
        self.assertEqual(self.post().data, {"status": "local_only", "origin": "native"})
        self.assertTrue(self.relay("native").data["can_delete_channel_message"])
        self.rooms.return_value = []
        self.assertTrue(self.relay("native").data["can_delete_channel_message"])
        self.assertFalse(self.relay("slack").data["can_delete_channel_message"])
        self.delete.assert_not_called()

    def test_slack_denial_and_processing_are_distinct_from_success(self):
        self.delete.return_value = SlackDeletionResult(5, "processing")
        self.assertEqual(self.post().status_code, 202)
        self.delete.side_effect = SlackDeletionError("slack_delete_not_allowed", http_status=403, detail="Denied.")
        response = self.post()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["error"], "slack_delete_not_allowed")

    def test_relay_read_is_bound_to_verified_user_room_origin_and_exact_event(self):
        self.assertEqual(self.relay(token=False).status_code, 403)
        for field in ("channel_id", "buzz_event_id", "origin"):
            self.assertEqual(self.relay(**{field: "invalid"}).status_code, 400)
        self.proof.return_value = False
        self.assertFalse(self.relay().data["can_delete_channel_message"])
        self.proof.assert_called_once_with(user=self.user, link=self.link)
        self.proof.return_value = True
        data = self.relay().data
        self.assertTrue(data["can_delete_channel_message"])
        self.assertEqual((data["channel_id"], data["buzz_event_id"], data["origin"]), (ROOM, EVENT, "slack"))
        self.grant.return_value = False
        self.assertFalse(self.relay().data["can_delete_channel_message"])
        self.delete.assert_not_called()

    def test_native_author_callback_after_moderation_cannot_delete_twice(self):
        self.mock(delivery, "guard_delivery")
        complete = self.mock(store, "complete_delivery")
        row = api.CommunityBridgeDelivery(
            pk=14, channel=self.channel, source_platform="buzz", target_platform="slack",
            source_message_id=EVENT, source_channel_id=ROOM, target_channel_id="CTEST", delivery_type="delete",
        )
        api.CommunityBridgeDelivery.objects.select_for_update.return_value.get.return_value = row
        removed = api.CommunityBridgeMessageLink.objects.filter.return_value
        removed.exists.return_value = True
        self.assertTrue(delivery.supersede_stale_mutation.__wrapped__(row.pk))
        complete.assert_called_once_with(delivery_id=row.pk)
        removed.filter.assert_called_once_with(source_deleted_at__isnull=True)
        removed.exists.return_value = False
        self.assertFalse(delivery.supersede_stale_mutation.__wrapped__(row.pk))
