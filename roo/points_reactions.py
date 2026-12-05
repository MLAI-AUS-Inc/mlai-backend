"""Authorize an approval from its original actor and the exact mirrored Roo summary."""

from datetime import datetime, timezone
import re

from django.conf import settings
from django.db.models import Q

from community_chat.models import CommunityChatDevice
from integrations.models import CommunityBridgeIdentityLink, CommunityBridgeMessageLink
from integrations.services.slack_emoji import emoji_to_slack_reaction
from roo.models import PointsAdmin, PointsRequest
from roo.permissions import FULL_POINTS_ADMIN_ROLES, is_points_admin
from roo.points_request_workflow import ROO_POINTS_CHANNEL_ID, approve_locked_request
from roo.services import PointsService


def verified_actor(event):
    since = datetime.fromtimestamp(event["created_at"], tz=timezone.utc)
    device = CommunityChatDevice.objects.select_related("user").filter(
        public_key=event["pubkey"], status="verified", revoked_at__isnull=True,
        verified_at__lte=since, user__is_active=True,
    ).first()
    return device.user if device else None


def approval_tick(text):
    return emoji_to_slack_reaction(text) in {"white_check_mark", "heavy_check_mark"}


def chat_approver_id(user):
    """Return the audit identity of a current Points Admin, including Slack-only grants."""
    if not user.is_active:
        return None
    slack_id = user.slack_id or ""
    if not slack_id:
        slack_id = CommunityBridgeIdentityLink.objects.filter(
            user=user, slack_workspace_id=settings.COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID,
            revoked_at__isnull=True,
        ).values_list("slack_user_id", flat=True).first() or ""
    if slack_id and slack_id in settings.POINTS_BOOTSTRAP_ADMIN_SLACK_IDS:
        return slack_id
    owner = Q(user=user)
    if slack_id:
        owner |= Q(user__isnull=True, slack_user_id=slack_id)
    if PointsAdmin.objects.filter(owner, is_active=True, role__in=FULL_POINTS_ADMIN_ROLES).exists():
        return slack_id or f"account:{user.community_chat_profile_id}"
    return None


def slack_reaction_admin(slack_id):
    """An account granted the role before linking Slack can approve from either client."""
    if not re.fullmatch(r"[UW][A-Z0-9]+", slack_id or "") or slack_id in {
        settings.SLACK_BRIDGE_BOT_USER_ID, settings.COMMUNITY_CHAT_ROO_SLACK_USER_ID,
    }:
        return False
    if is_points_admin(slack_id):
        return True
    user = PointsService.get_user_by_slack_id(slack_id)
    if user is None:
        link = CommunityBridgeIdentityLink.objects.select_related("user").filter(
            slack_workspace_id=settings.COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID, slack_user_id=slack_id,
            revoked_at__isnull=True, user__is_active=True,
        ).first()
        if link and not link.user.slack_id:
            user = link.user
    return bool(user and chat_approver_id(user))


def approve_mirrored_reaction(delivery, destination_parent):
    """Called inside the transaction that acknowledges the mirrored reaction."""
    channel = delivery.channel
    if (not delivery.receipt_id or not destination_parent or not channel.enabled
            or channel.audience != "community" or channel.slack_visibility != "public"
            or not channel.sync_replies or channel.mirror_decision != "mirror"
            or channel.hold_reason or channel.slack_archived or channel.slack_deleted
            or channel.slack_workspace_id != settings.COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID
            or channel.destination_platform != "buzz"):
        return
    if not delivery.payload.get("source_author_id"):
        return
    links = CommunityBridgeMessageLink.objects.filter(
        channel=channel, source_deleted_at__isnull=True, destination_deleted_at__isnull=True,
    )
    requests = PointsRequest.objects.select_for_update().filter(manual_time_key__isnull=True)
    if delivery.source_platform == "buzz" and delivery.target_platform == "slack":
        _approve_from_chat(delivery, destination_parent, links, requests)
    elif delivery.source_platform == "slack" and delivery.target_platform == "buzz":
        _approve_from_slack(delivery, destination_parent, links, requests)


def _approve_from_chat(delivery, destination_parent, links, requests):
    channel = delivery.channel
    author = delivery.payload["source_author_id"]
    raw = delivery.receipt.payload
    if (delivery.source_channel_id != channel.destination_channel_id
            or delivery.target_channel_id != channel.slack_channel_id
            or not settings.COMMUNITY_CHAT_ROO_SLACK_USER_ID
            or raw.get("kind") != 7 or raw.get("event_id") != delivery.source_message_id
            or raw.get("pubkey") != author or type(raw.get("created_at")) is not int):
        return
    if not links.filter(
        source_platform="slack", source_channel_id=channel.slack_channel_id,
        source_message_id=destination_parent, source_author_id=settings.COMMUNITY_CHAT_ROO_SLACK_USER_ID,
        destination_platform="buzz", destination_channel_id=channel.destination_channel_id,
        destination_message_id=delivery.source_parent_message_id,
    ).exists():
        return
    matches = list(requests.filter(
        native_channel_id__isnull=True, slack_channel_id=channel.slack_channel_id,
        slack_summary_message_ts=destination_parent,
    )[:2])
    if len(matches) != 1 or matches[0].status != "pending":
        return
    row = matches[0]
    actor = verified_actor(raw)
    admin_id = chat_approver_id(actor) if actor else None
    if admin_id:
        from .views import get_or_create_user_for_slack_id
        recipient = get_or_create_user_for_slack_id(row.target_slack_id)
        approve_locked_request(row, recipient, admin_slack_id=admin_id, admin=actor, recover_slack=True)


def _approve_from_slack(delivery, destination_parent, links, requests):
    channel = delivery.channel
    author = delivery.payload["source_author_id"]
    raw = delivery.receipt.payload
    # History and reaction repair also create deliveries. Only a real Slack
    # Events API addition can authorize a new award.
    event = raw.get("event") or {}
    if (channel.destination_channel_id != str(ROO_POINTS_CHANNEL_ID)
            or delivery.source_channel_id != channel.slack_channel_id
            or delivery.target_channel_id != channel.destination_channel_id
            or raw.get("team_id") != channel.slack_workspace_id
            or delivery.payload.get("signed_slack_reaction") is not True
            or event.get("type") != "reaction_added" or event.get("user") != author
            or event.get("reaction") not in {"white_check_mark", "heavy_check_mark"}
            or (event.get("item") or {}).get("channel") != channel.slack_channel_id
            or (event.get("item") or {}).get("ts") != delivery.source_parent_message_id):
        return
    row = requests.filter(status="pending", native_channel_id=ROO_POINTS_CHANNEL_ID, native_summary_id=destination_parent,
                          native_recipient__is_active=True).first()
    if row is None or not links.filter(
        source_platform="buzz", source_channel_id=channel.destination_channel_id,
        source_message_id=destination_parent, destination_platform="slack",
        destination_channel_id=channel.slack_channel_id, destination_message_id=delivery.source_parent_message_id,
    ).exists():
        return
    if slack_reaction_admin(author):
        approve_locked_request(row, row.native_recipient, admin_slack_id=author,
                               admin=PointsService.get_user_by_slack_id(author))
