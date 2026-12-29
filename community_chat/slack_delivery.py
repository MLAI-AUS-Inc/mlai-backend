"""A sender's read-only receipt for one public Chat post or thread reply."""

import re
from uuid import UUID

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from integrations.models import (
    CommunityBridgeChannel, CommunityBridgeDelivery, CommunityBridgeMessageLink,
    SlackDmMirrorConversation, SlackDmMirrorGrant,
)
from integrations.services.community_bridge import community_delivery, member_attempts, member_delivery
from integrations.services.community_bridge.member_channels import member_channel_in_scope
from integrations.services.slack_chat_catalog import member_channel_room_id
from integrations.services.slack_member_devices import member_device_key_allowed

from .authentication import CommunityChatAccountAuthentication
from .throttles import CommunityChatScopedThrottle


def _visible_room(user_id, key, room):
    if not member_device_key_allowed(user_id, key):
        return None
    channels = list(CommunityBridgeChannel.objects.filter(
        destination_platform="buzz", destination_channel_id=room,
    )[:2])
    if len(channels) != 1:
        return None
    channel = channels[0]
    if (not channel.enabled or channel.mirror_decision != "mirror" or channel.hold_reason
            or channel.slack_visibility != "public" or channel.slack_deleted or channel.slack_archived
            or not member_channel_in_scope(channel.slack_workspace_id, channel.slack_channel_id)
            or SlackDmMirrorConversation.objects.filter(mlai_channel_id=room).exists()):
        return None
    if channel.audience == "community":
        return channel
    if channel.audience == "members":
        grant = SlackDmMirrorGrant.objects.select_related("user", "connection").filter(
            user_id=user_id, slack_workspace_id=channel.slack_workspace_id,
            status="active", revoked_at__isnull=True,
        ).first()
        if grant and member_channel_room_id(grant, key, channel, catalog_kinds="public_channel") == room:
            return channel
    return None


def _confirmed(channel, row, link, attempt, key, user_id):
    """Only an acknowledged immutable create and its matching live link prove delivery."""
    stamp = community_delivery.MEMBER_STAMP if channel.audience == "community" else member_delivery.MEMBER_STAMP
    command = row.payload.get(stamp)
    if (not row.completed_at or not link or link.source_author_id != key
            or row.payload.get(member_attempts.CONFLICT_KEY)
            or link.destination_channel_id != channel.slack_channel_id
            or link.source_deleted_at or link.destination_deleted_at
            or link.source_parent_message_id != row.source_parent_message_id
            or not isinstance(link.destination_payload, dict) or not isinstance(command, dict)
            or (channel.audience == "community" and command.get("mapping") != member_delivery._identity(channel))
            or (channel.audience == "members" and command.get("scope") != member_delivery.scope_for(channel))
            or not isinstance(attempt, dict) or attempt.get("status") != "acknowledged"
            or attempt.get("command_hash") != member_attempts.command_hash(command)):
        return False
    actor, wire = command.get("actor"), command.get("wire")
    if (not isinstance(actor, dict) or actor != link.destination_payload.get("poster")
            or actor.get("kind") not in {"member", "bot"} or not actor.get("slack_user_id")
            or (channel.audience == "members" and actor.get("kind") != "member")
            or actor.get("user_id") != user_id or actor.get("public_key") != key
            or actor.get("workspace_id") != channel.slack_workspace_id
            or not isinstance(wire, dict) or not isinstance(wire.get("kwargs"), dict)
            or wire.get("method") != member_delivery.WRITES["create"]
            or wire["kwargs"].get("thread_ts", "") != link.destination_parent_message_id
            or wire.get("parent") != link.destination_parent_message_id
            or wire["kwargs"].get("channel") != channel.slack_channel_id
            or not wire["kwargs"].get("client_msg_id") or not wire.get("text_hash")):
        return False
    response = member_attempts.response_from_receipt(attempt.get("receipt"), actor, wire, "create")
    return bool(response and response["ts"] == link.destination_message_id)


def public_create_unsent(channel, payload):
    """Check a terminal, unlinked create for proof that no Slack post was made."""
    if not isinstance(payload, dict) or member_attempts.CONFLICT_KEY in payload:
        return False
    mapping = member_delivery._identity(channel)
    community = channel.audience == "community"
    if community:
        if (payload.get(community_delivery.ENQUEUE) != {"version": 1, "mapping": mapping}
                or member_delivery.MEMBER_STAMP in payload or member_delivery.SLACK_STAMP in payload):
            return False
        stamp = community_delivery.MEMBER_STAMP
    elif channel.audience == "members":
        identity = payload.get(member_delivery.SLACK_STAMP)
        if (not isinstance(identity, dict) or identity.get("version") != 1 or identity.get("mapping") != mapping
                or not identity.get("intent_hash") or not identity.get("client_msg_id")
                or community_delivery.MEMBER_STAMP in payload or community_delivery.ENQUEUE in payload):
            return False
        stamp = member_delivery.MEMBER_STAMP
    else:
        return False
    # A command without a matching attempt could be legacy or incomplete.
    if stamp not in payload:
        return member_attempts.ATTEMPT_KEY not in payload
    command = payload[stamp]
    attempt = payload.get(member_attempts.ATTEMPT_KEY)
    if (not isinstance(command, dict) or command.get("version") != 1 or not isinstance(attempt, dict)
            or attempt.get("status") != "not_sent" or attempt.get("receipt") is not None
            or attempt.get("command_hash") != member_attempts.command_hash(command)):
        return False
    wire = command.get("wire")
    if (not isinstance(wire, dict) or wire.get("method") != member_delivery.WRITES["create"]
            or not isinstance(wire.get("kwargs"), dict)
            or wire["kwargs"].get("channel") != channel.slack_channel_id):
        return False
    if community:
        return command.get("mapping") == mapping
    from integrations.services.community_bridge.buzz import BuzzBridgeError
    try:
        return command.get("scope") == member_delivery.scope_for(channel)
    except BuzzBridgeError:
        return False


def _rejection_reason(error):
    # Expose only fixed categories. Never return arbitrary worker or provider errors.
    if error in {
        "PublicBridgeConsentRequired: Community sharing requires a current verified account device",
        "PublicBridgeConsentRequired: Community sender device is no longer current",
    }:
        return "device"
    if error == "PublicBridgeConsentRequired: Current AI sharing permission is required":
        return "ai_sharing"
    if error in {"MemberDeliveryUnavailable: not_a_slack_member", "MemberDeliveryUnavailable: poster_unavailable",
                 "MemberDeliveryUnavailable: original_member_poster_unavailable"}:
        return "slack_connection"
    return "other"


def delivery_status(user_id, key, room, event):
    """Unknown also covers foreign events, stale mappings and contradictory evidence."""
    channel = _visible_room(user_id, key, room)
    if channel is None:
        return None
    source = dict(channel=channel, source_platform="buzz", source_channel_id=room, source_message_id=event)
    rows = list(CommunityBridgeDelivery.objects.filter(
        **source, target_platform="slack", target_channel_id=channel.slack_channel_id,
        delivery_type="create", payload__source_author_id=key,
    )[:2])
    if len(rows) != 1:
        return None
    row = rows[0]
    payload = row.payload
    if (not isinstance(payload, dict) or payload.get("source_author_id") != key
            or payload.get("source_channel_id") != room or payload.get("source_message_id") != event
            or payload.get("delivery_type") != "create"):
        return None
    if row.status in {"pending", "waiting_parent", "processing", "failed"}:
        return {"status": "pending"}
    link = CommunityBridgeMessageLink.objects.filter(**source, destination_platform="slack").first()
    attempt = payload.get(member_attempts.ATTEMPT_KEY)
    if row.status == "completed" and _confirmed(channel, row, link, attempt, key, user_id):
        return {
            "status": "delivered",
            "slack_url": (f"https://app.slack.com/client/{channel.slack_workspace_id}/"
                          f"{channel.slack_channel_id}?message_ts={link.destination_message_id}"),
        }
    # A terminal row can still represent a lost response after a provider write.
    if row.status == "dead" and not link and public_create_unsent(channel, payload):
        return {"status": "rejected", "reason": _rejection_reason(row.last_error)}
    return None


class SlackDeliveryView(APIView):
    """Read the signed-in device's own public delivery. Never retry it."""

    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (CommunityChatScopedThrottle,)
    community_chat_throttle_scope = "community_chat_slack_delivery"

    def get(self, request):
        params = request.query_params
        room, event = params.get("channel_id", ""), params.get("buzz_event_id", "")
        try:
            room_id = UUID(room)
            valid = (set(params) == {"channel_id", "buzz_event_id"}
                     and all(len(params.getlist(k)) == 1 for k in params)
                     and str(room_id) == room and room_id.int and re.fullmatch(r"[a-f0-9]{64}", event))
        except ValueError:
            valid = False
        if valid:
            result = delivery_status(request.user.pk, request.community_chat_public_key, room, event)
            response = Response(result or {"status": "unknown"})
        else:
            response = Response({"error": "invalid_delivery_target"}, status=400)
        response["Cache-Control"] = "private, no-store"
        return response
