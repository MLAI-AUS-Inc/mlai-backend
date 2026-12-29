"""Slack-first deletion of one channel message by a verified MLAI moderator."""

import re
from uuid import UUID

from django.db.models import Q
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from integrations.models import (
    CommunityBridgeChannel,
    CommunityBridgeDelivery,
    CommunityBridgeMessageLink,
    SlackDmMirrorConversation,
)
from integrations.services.community_bridge.deletion import SlackDeletionError
from integrations.services.community_bridge.moderation import check_room as _check_room

from .authentication import CommunityChatAccountAuthentication
from .permissions import can_delete_channel_messages, has_verified_installation, verified_device_user
from .serializers import CommunityChatSlackDeleteSerializer
from .throttles import CommunityChatScopedThrottle


class _ModerateDeleteSerializer(CommunityChatSlackDeleteSerializer):
    channel_id = serializers.UUIDField()

    def validate(self, attrs):
        # Only the stored link can supply Slack coordinates or message origin.
        if set(self.initial_data) != set(self.fields) or not attrs["channel_id"].int:
            raise serializers.ValidationError("Invalid deletion target.")
        return attrs


def _unavailable():
    return SlackDeletionError(
        "slack_mirror_unavailable", http_status=409,
        detail="The Slack message could not be verified. The message was not deleted.",
    )


def _unsent_native_message(channel, event_id):
    """Only a terminal, never-dispatched Community create proves Chat-only status.

    A missing link may be a create still in flight, including a lost Slack
    acknowledgement. Failed attempts or exhausted retries alone prove nothing.
    """
    from integrations.services.community_bridge import community_delivery, member_delivery

    if channel.audience != "community":
        return False
    creates = list(CommunityBridgeDelivery.objects.filter(
        channel=channel, source_platform="buzz", source_channel_id=channel.destination_channel_id,
        source_message_id=event_id, target_platform="slack", delivery_type="create",
    ).values("status", "payload", "target_channel_id")[:2])
    if len(creates) != 1:
        return False
    row = creates[0]
    payload = row["payload"] or {}
    return (
        row["status"] == "dead" and row["target_channel_id"] == channel.slack_channel_id
        and payload.get(community_delivery.ENQUEUE) == {"version": 1, "mapping": member_delivery._identity(channel)}
        and not {community_delivery.MEMBER_STAMP, member_delivery.MEMBER_STAMP,
                 member_delivery.SLACK_STAMP, "_member_network_attempt_v1"}.intersection(payload)
    )


def _target_link(public_key, channel_id, event_id):
    """Resolve both directions by exact room and event, rejecting ambiguous links."""
    if SlackDmMirrorConversation.objects.filter(mlai_channel_id=channel_id).exists():
        raise _unavailable()
    rooms = list(CommunityBridgeChannel.objects.filter(
        destination_platform="buzz", destination_channel_id=channel_id,
    )[:2])
    # A moved thread can still have a Slack copy in its original room. Do not
    # mistake a mismatched link for an unmapped message and remove only Chat.
    links = list(CommunityBridgeMessageLink.objects.select_related("channel").filter(
        Q(source_platform="slack", destination_platform="buzz", destination_message_id=event_id)
        | Q(source_platform="buzz", destination_platform="slack", source_message_id=event_id)
    )[:2])
    if not rooms and not links:
        # The relay independently checks the signer, event kind and live room ACL.
        return None
    if len(rooms) != 1 or len(links) > 1:
        raise _unavailable()
    channel = rooms[0]
    _check_room(channel, public_key)
    if not links:
        if _unsent_native_message(channel, event_id):
            return None
        raise SlackDeletionError(
            "slack_mirror_pending", http_status=409,
            detail="Chat hasn’t confirmed the Slack copy yet. Try again shortly.",
        )
    link = links[0]
    slack_source = link.source_platform == "slack"
    linked_room = link.destination_channel_id if slack_source else link.source_channel_id
    slack_channel = link.source_channel_id if slack_source else link.destination_channel_id
    slack_ts = link.source_message_id if slack_source else link.destination_message_id
    if (link.channel_id != channel.pk or linked_room != channel_id or slack_channel != channel.slack_channel_id
            or not re.fullmatch(r"[0-9]{1,20}\.[0-9]{1,9}", slack_ts)
            or not isinstance(link.source_payload, dict)
            or (link.source_payload or {}).get("delivery_type", "create") != "create"):
        raise _unavailable()
    return link


def relay_delete_decision(public_key, query):
    """Return a read-only, event-bound decision for the authenticated relay."""
    from integrations.services.community_bridge.moderation import has_confirmed_slack_deletion

    channel_id = query.get("channel_id", "")
    event_id = query.get("buzz_event_id", "")
    origin = query.get("origin")
    try:
        room = UUID(channel_id)
    except ValueError:
        return None
    if (not room.int or str(room) != channel_id or not re.fullmatch(r"[a-f0-9]{64}", event_id)
            or origin not in ("slack", "native")):
        return None
    user = verified_device_user(public_key)
    allowed = False
    if can_delete_channel_messages(user):
        try:
            link = _target_link(public_key, channel_id, event_id)
        except SlackDeletionError:
            pass
        else:
            if link is None:
                allowed = origin == "native"
            elif (link.source_platform == "slack") == (origin == "slack"):
                allowed = has_confirmed_slack_deletion(user=user, link=link)
    return {
        "channel_id": channel_id, "buzz_event_id": event_id, "origin": origin,
        "can_delete_channel_message": allowed,
    }


class ModerateMessageDeleteView(APIView):
    """Authorize one post deletion and remove its Slack copy before local removal."""

    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (CommunityChatScopedThrottle,)
    community_chat_throttle_scope = "community_chat_slack_delete"

    def post(self, request):
        from integrations.services.community_bridge.moderation import delete_moderated_slack_message

        key = request.community_chat_public_key
        if not has_verified_installation(request.user, key, request.community_chat_installation_id):
            return Response({"error": "device_unverified", "detail": "Verify this device on your MLAI account first."}, status=403)
        if not can_delete_channel_messages(request.user):
            return Response({"error": "channel_delete_forbidden", "detail": "You can’t delete this message."}, status=403)

        serializer = _ModerateDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            link = _target_link(key, str(data["channel_id"]), data["buzz_event_id"])
            if link is None:
                return Response({"status": "local_only", "origin": "native"})
            result = delete_moderated_slack_message(
                user=request.user, device_public_key=key, link=link,
                idempotency_key=data["idempotency_key"],
            )
        except SlackDeletionError as exc:
            return _failure(request, exc)

        return Response({
            "origin": "slack" if link.source_platform == "slack" else "native",
            "request_id": result.request_id, "status": result.status,
        }, status=202 if result.status == "processing" else 200)


def _failure(request, exc):
    body = {"error": exc.code, "detail": exc.detail}
    if exc.code == "slack_reauthorization_required":
        from integrations.services.external_connectors import (
            ConnectorConfigurationError, build_community_chat_slack_authorization_url,
        )

        try:
            session = getattr(request, "community_chat_account_session", None)
            if session is None:
                raise ConnectorConfigurationError("The current Chat account session is unavailable.")
            body["connect_url"] = build_community_chat_slack_authorization_url(
                request.user, moderation_session=session,
            )
        except ConnectorConfigurationError:
            body["detail"] = "Slack reconnection is temporarily unavailable."
    return Response(body, status=exc.http_status)
