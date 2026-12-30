"""Resolve Public Roo's actor from a completed, authenticated Chat delivery."""

import re

from django.conf import settings
from django.contrib.auth import get_user_model

from community_chat.privacy import has_ai_consent
from integrations.models import (
    CommunityBridgeDelivery, CommunityBridgeIdentityLink, CommunityBridgeMessageLink,
    CommunityBridgePlatform, SlackDmMirrorGrant,
)
from integrations.services import slack_dm_mirror as dm, slack_member_access as access
from integrations.services.slack_chat_catalog import public_channels_enabled
from integrations.services.slack_channel_mentions import render_slack_mentions
from integrations.services.slack_roo import public_roo_target
from .identity import community_account_for_key, verified_identity_for_buzz
from .native_mentions import native_mention_tags, native_recipient_targets


def _acknowledged_create(link, poster):
    """Require the exact immutable provider acknowledgement behind a new link."""
    from .member_attempts import ATTEMPT_KEY, command_hash, response_from_receipt
    delivery = CommunityBridgeDelivery.objects.filter(
        channel_id=link.channel_id, source_platform="buzz", target_platform="slack",
        source_channel_id=link.source_channel_id, source_message_id=link.source_message_id,
        target_channel_id=link.destination_channel_id, delivery_type="create",
    ).first()
    if delivery is None or delivery.status in {"pending", "processing", "waiting_parent"}:
        raise BridgeActorError("bridge_delivery_pending", 409)
    payload = delivery.payload if isinstance(delivery.payload, dict) else {}
    command, attempt = payload.get("_community_delivery_v1"), payload.get(ATTEMPT_KEY)
    wire = command.get("wire") if isinstance(command, dict) else None
    fact = attempt.get("receipt") if isinstance(attempt, dict) else None
    if (delivery.status != "completed" or not delivery.completed_at
            or payload.get("source_author_id") != link.source_author_id
            or not isinstance(command, dict) or command.get("actor") != poster
            or not isinstance(wire, dict) or not isinstance(wire.get("kwargs"), dict)
            or wire["kwargs"].get("channel") != link.destination_channel_id
            or wire["kwargs"].get("thread_ts", "") != link.destination_parent_message_id
            or wire.get("parent") != link.destination_parent_message_id
            or wire.get("text_hash") != (link.destination_payload or {}).get("text_hash")
            or not wire["kwargs"].get("client_msg_id")
            or not isinstance(attempt, dict) or attempt.get("status") != "acknowledged"
            or attempt.get("command_hash") != command_hash(command)
            or not isinstance(fact, dict) or fact.get("ts") != link.destination_message_id):
        raise BridgeActorError("bridge_actor_unverified", 403)
    if response_from_receipt(fact, poster, wire, "create") is None:
        raise BridgeActorError("bridge_actor_unverified", 403)
    return payload


def _verified_member_poster(link, poster, account, bridge_user_id):
    """Revalidate the acknowledged original account/grant without provider I/O."""
    from .member_delivery import _binding, _poster_owner

    if (_poster_owner(poster) is None or poster.get("user_id") != account["user_id"]
            or poster.get("public_key") != link.source_author_id
            or poster.get("workspace_id") != link.channel.slack_workspace_id
            or poster.get("slack_user_id") != bridge_user_id):
        raise BridgeActorError("bridge_actor_unverified", 403)
    original = _acknowledged_create(link, poster)
    grant = SlackDmMirrorGrant.objects.select_related("user", "connection").filter(
        pk=poster["grant_id"], user_id=account["user_id"], connection_id=poster["connection_id"],
        slack_workspace_id=poster["workspace_id"], slack_user_id=bridge_user_id,
        status="active", revoked_at__isnull=True,
    ).first()
    try:
        authority = dm._capture_slack_grant_api_authority(grant, refresh_token=False) if grant else None
        valid = bool(grant and access.enabled()
                     and _binding(authority, link.source_author_id) == poster
                     and public_channels_enabled(grant, authority=authority)
                     and "chat:write" in authority.scopes
                     and access._membership_state(grant, access._membership(grant, link.destination_channel_id)) == "joined")
    except (AttributeError, TypeError, ValueError, dm.SlackDmMirrorError):
        valid = False
    if not valid:
        raise BridgeActorError("bridge_actor_unverified", 403)
    return original


class BridgeActorError(ValueError):
    """A missing or unauthorized bridge actor, with an HTTP retry contract."""

    def __init__(self, code, status):
        super().__init__(code)
        self.code = code
        self.status = status


def resolve_roo_actor(*, workspace_id, channel_id, message_id, thread_ts, bridge_user_id, purpose="mention",
                      image_sha256=None):
    """Resolve an exact Slack message; caller text and display names confer no authority.

    Only public bridge records are supported here. Private mirrors have their own
    owner/consent boundary and must not acquire public-channel authority.
    """
    fields = {
        "workspace_id": (workspace_id, r"T[A-Z0-9]+"),
        "channel_id": (channel_id, r"C[A-Z0-9]+"),
        "message_id": (message_id, r"[0-9]{10,}\.[0-9]+"),
        "thread_ts": (thread_ts, r"[0-9]{10,}\.[0-9]+"),
        "bridge_user_id": (bridge_user_id, r"[UW][A-Z0-9]+"),
    }
    if any(not isinstance(value, str) or not re.fullmatch(pattern, value)
           for value, pattern in fields.values()):
        raise BridgeActorError("invalid_bridge_context", 400)
    if image_sha256 is not None and (purpose != "community_post" or not re.fullmatch(r"[0-9a-f]{64}", image_sha256)):
        raise BridgeActorError("invalid_bridge_context", 400)
    if purpose not in {"mention", "link_love", "thread_award_recipient", "community_post"}:
        raise BridgeActorError("invalid_bridge_context", 400)
    if purpose == "thread_award_recipient" and thread_ts == message_id:
        raise BridgeActorError("invalid_bridge_context", 400)
    if purpose == "link_love" and (
        channel_id != getattr(settings, "ROO_LINK_LOVE_SLACK_CHANNEL_ID", "")
        or thread_ts == message_id
    ):
        raise BridgeActorError("invalid_bridge_context", 400)
    expected_bot = str(getattr(settings, "SLACK_BRIDGE_BOT_USER_ID", "") or "")
    target = public_roo_target()
    if not expected_bot or not target or target[0] != workspace_id:
        if purpose == "thread_award_recipient":
            raise BridgeActorError("bridge_context_unavailable", 503)
        raise BridgeActorError("unknown_bridge_sender", 404)

    link = CommunityBridgeMessageLink.objects.select_related("channel").filter(
        source_platform=CommunityBridgePlatform.BUZZ,
        destination_platform=CommunityBridgePlatform.SLACK,
        destination_channel_id=channel_id,
        destination_message_id=message_id,
        channel__slack_workspace_id=workspace_id,
        channel__slack_channel_id=channel_id,
        channel__destination_platform=CommunityBridgePlatform.BUZZ,
    ).first()
    # Slack may deliver app_mention before the posting worker commits its link.
    # Never acknowledge that race as a permanently handled mention.
    if link is None:
        if bridge_user_id != expected_bot and not CommunityBridgeIdentityLink.objects.filter(
            slack_workspace_id=workspace_id, slack_user_id=bridge_user_id,
            user__is_active=True, revoked_at__isnull=True,
        ).exists():
            raise BridgeActorError("unknown_bridge_sender", 404)
        raise BridgeActorError("bridge_delivery_pending", 409)
    if (not link.channel.enabled or link.channel.audience != "community"
            or link.channel.slack_visibility != "public" or link.channel.slack_archived
            or link.channel.slack_deleted or link.channel.hold_reason
            or link.channel.mirror_decision != "mirror"
            or link.source_deleted_at or link.destination_deleted_at
            or link.source_channel_id != link.channel.destination_channel_id
            or thread_ts != (link.destination_parent_message_id or link.destination_message_id)
            or not re.fullmatch(r"[0-9a-f]{64}", link.source_message_id)):
        raise BridgeActorError("bridge_context_revoked", 403)

    account = community_account_for_key(slack_workspace_id=workspace_id, buzz_pubkey=link.source_author_id)
    if account is None:
        raise BridgeActorError("bridge_actor_unverified", 403)
    destination = link.destination_payload if isinstance(link.destination_payload, dict) else {}
    poster = destination.get("poster")
    original = None
    if isinstance(poster, dict) and poster.get("kind") == "member":
        original = _verified_member_poster(link, poster, account, bridge_user_id)
        posting_mode = "member"
    elif (bridge_user_id == expected_bot and (poster is None or poster == {"kind": "bot"}
            or isinstance(poster, dict) and poster.get("kind") == "bot"
            and poster.get("user_id") == account["user_id"]
            and poster.get("public_key") == link.source_author_id
            and poster.get("workspace_id") == workspace_id
            and poster.get("slack_user_id") == expected_bot)):
        if isinstance(poster, dict) and poster.get("user_id") is not None:
            original = _acknowledged_create(link, poster)
        posting_mode = "bot"
    else:
        if purpose == "thread_award_recipient":
            raise BridgeActorError("bridge_actor_unverified", 403)
        raise BridgeActorError("unknown_bridge_sender", 404)
    if purpose in {"link_love", "thread_award_recipient", "community_post"}:
        # Thread rewards need the completed delivery receipt, even for legacy
        # bot links. This grants no general Roo or points-admin authority.
        if not isinstance(poster, dict) or poster.get("user_id") is None:
            raise BridgeActorError("bridge_actor_unverified", 403)
        # Both posting modes above have verified the original create receipt.
        if getattr(settings, "COMMUNITY_CHAT_AI_CONSENT_REQUIRED", True) and not has_ai_consent(account["user_id"]):
            raise BridgeActorError("bridge_actor_consent_required", 403)
        if purpose == "community_post":
            return _community_post(
                {key: value for key, (value, _) in fields.items()}, link, original, account,
                posting_mode, target[1], image_sha256,
            )
        if purpose == "thread_award_recipient":
            return {
                **{key: value for key, (value, _) in fields.items()},
                "purpose": purpose, "actor_profile_id": account["user_profile_id"],
                "display_name": account["display_name"], "actor_slack_user_id": account["slack_user_id"],
            }
        root_link = CommunityBridgeMessageLink.objects.filter(
            source_platform=CommunityBridgePlatform.BUZZ,
            destination_platform=CommunityBridgePlatform.SLACK,
            destination_channel_id=channel_id, destination_message_id=thread_ts,
            channel_id=link.channel_id,
        ).first()
        root_account = community_account_for_key(
            slack_workspace_id=workspace_id, buzz_pubkey=root_link.source_author_id,
        ) if root_link else None
        # A rotated/revoked root signing device must not let its owner earn on
        # their own post. The worker's frozen poster retains the original owner.
        root_destination = root_link.destination_payload if root_link else {}
        root_poster = root_destination.get("poster") if isinstance(root_destination, dict) else None
        owns_root = (bool(root_account and root_account["user_id"] == account["user_id"])
                     or isinstance(root_poster, dict) and root_poster.get("user_id") == account["user_id"])
        return {
            **{key: value for key, (value, _) in fields.items()},
            "purpose": "link_love", "actor_profile_id": account["user_profile_id"],
            "actor_slack_user_id": account["slack_user_id"],
            "source_event_id": link.source_message_id,
            "is_root_author": owns_root,
            "text": str((link.source_payload or {}).get("text") or ""),
        }
    identity = verified_identity_for_buzz(
        slack_workspace_id=workspace_id, buzz_pubkey=link.source_author_id,
    )
    if identity is None and posting_mode == "bot":
        # Every delivery check above passed: this is a genuine Chat message by
        # a verified MLAI account whose only gap is a Slack identity link.
        # Roo can tell this sender how to fix it; it still cannot act for them.
        raise BridgeActorError("bridge_actor_slack_unlinked", 403)
    if (not identity or identity.get("identity_source") != "mlai_account"
            or not identity.get("user_profile_id")
            or identity.get("user_profile_id") != account["user_profile_id"]
            or identity.get("slack_workspace_id") != workspace_id
            or not re.fullmatch(r"[UW][A-Z0-9]+", identity.get("slack_user_id") or "")
            or posting_mode == "member" and identity.get("slack_user_id") != bridge_user_id
            or identity["slack_user_id"] == expected_bot):
        raise BridgeActorError("bridge_actor_unverified", 403)
    if getattr(settings, "COMMUNITY_CHAT_AI_CONSENT_REQUIRED", True):
        user = get_user_model().objects.filter(
            community_chat_profile_id=identity["user_profile_id"], is_active=True,
        ).first()
        if user is None or not has_ai_consent(user.pk):
            raise BridgeActorError("bridge_actor_consent_required", 403)

    payload = link.source_payload or {}
    try:
        text, mentions = render_slack_mentions(
            str(payload.get("text") or ""),
            (payload.get("metadata") or {}).get("slack_mention_tags") or [],
        )
    except ValueError as exc:
        raise BridgeActorError("roo_not_explicitly_mentioned", 403) from exc
    if target[1] not in mentions:
        raise BridgeActorError("roo_not_explicitly_mentioned", 403)
    try:
        native_tags = native_mention_tags(
            str(payload.get("text") or ""),
            (payload.get("metadata") or {}).get("mlai_mention_tags") or [],
        )
        recipients = native_recipient_targets(
            workspace_id=workspace_id, text=str(payload.get("text") or ""),
            tags=native_tags,
            bindings=(payload.get("metadata") or {}).get("mlai_mention_bindings"),
            slack_mentions=set(mentions) - {target[1]},
        )
    except ValueError as exc:
        raise BridgeActorError("invalid_native_mentions", 403) from exc
    return {
        **{key: value for key, (value, _) in fields.items()},
        "version": 2,
        "posting_mode": posting_mode,
        "actor_profile_id": account["user_profile_id"],
        "recipient_targets": recipients,
        "source_labels": list(dict.fromkeys(tag[2] for tag in native_tags)),
        "user_id": identity["slack_user_id"],
        "source_event_id": link.source_message_id,
        "text": text,
    }


MEME_ROOM = ("T05N9C1QSJC", "C05N9C1R4SC")


def _community_post(scope, link, original, account, mode, bot, image_sha256):
    """An observation of a public original. Never delegate an explicit command."""
    from . import voice

    if (not isinstance(original, dict) or not isinstance(link.source_payload, dict)
            or original.get("text") != link.source_payload.get("text")
            or original.get("metadata") != link.source_payload.get("metadata")
            or link.source_payload.get("delivery_type", "create") != "create"):
        raise BridgeActorError("bridge_context_revoked", 403)
    identity = verified_identity_for_buzz(
        slack_workspace_id=scope["workspace_id"], buzz_pubkey=link.source_author_id,
    )
    alias = ""
    if (identity and identity.get("identity_source") == "mlai_account"
            and identity.get("user_profile_id") == account["user_profile_id"]
            and identity.get("slack_workspace_id") == scope["workspace_id"]
            and identity.get("slack_user_id") == account["slack_user_id"]
            and re.fullmatch(r"[UW][A-Z0-9]+", account["slack_user_id"] or "")
            and account["slack_user_id"] not in {bot, settings.SLACK_BRIDGE_BOT_USER_ID}):
        alias = account["slack_user_id"]
    if mode == "member" and alias != scope["bridge_user_id"]:
        raise BridgeActorError("bridge_actor_unverified", 403)

    metadata = original.get("metadata") or {}
    text = str(original.get("text") or "")
    try:
        rendered, mentions = render_slack_mentions(text, metadata.get("slack_mention_tags") or [])
    except ValueError as exc:
        raise BridgeActorError("invalid_native_mentions", 403) from exc
    # Only signed tags may turn into Slack identity tokens. A literal tag typed
    # into Chat must never promote a channel message to an explicit action.
    if "<@" in text or "<!" in text:
        raise BridgeActorError("invalid_native_mentions", 403)

    images = metadata.get(voice.IMAGE_META) or []
    files = metadata.get(voice.FILE_META) or []
    media = bool(images or files or metadata.get(voice.META) or original.get("attachments"))
    eligible = (
        (scope["workspace_id"], scope["channel_id"]) == MEME_ROOM
        and scope["thread_ts"] == scope["message_id"] and not link.source_parent_message_id
        and not mentions and not metadata.get("mlai_mention_tags") and not metadata.get(voice.META)
        and isinstance(images, list) and 1 <= len(images) <= 3
        and all(voice._valid_image(item) and item["url"] and item["url"] in text for item in images)
        and sum(item["size"] for item in images) <= 8 * 1024 * 1024
        and all(item.get("mime") == "image/webp" and item.get("sha256") in {
            image["sha256"] for image in images
        } for item in files)
    )
    if image_sha256 is not None:
        match = next((item for item in images if item["sha256"] == image_sha256), None) if eligible else None
        if not match:
            raise BridgeActorError("bridge_context_revoked", 403)
        return _read_meme_image(scope, link, match)
    if eligible:
        rendered = voice.strip_image_links(rendered, [item["url"] for item in images])
    return {
        **scope, "purpose": "community_post", "posting_mode": mode,
        "actor_profile_id": account["user_profile_id"], "actor_slack_user_id": alias,
        "source_event_id": link.source_message_id, "text": rendered, "mentions_roo": bot in mentions,
        "has_media": media, "images": [
            {key: item[key] for key in ("sha256", "mime", "size")} for item in images
        ] if eligible else [],
    }


def _read_meme_image(scope, link, item):
    """Only read a signed attachment on the verified event, never a supplied URL."""
    import hashlib
    from .buzz import BuzzBridgeClient, BuzzBridgeError

    try:
        data = BuzzBridgeClient.read_image(
            channel_id=link.source_channel_id, slack_workspace_id=scope["workspace_id"],
            slack_channel_id=scope["channel_id"], event_id=link.source_message_id,
            author_id=link.source_author_id, sha256=item["sha256"], size=item["size"],
            mime=item["mime"], ext=item["ext"],
        )
    except BuzzBridgeError as exc:
        raise BridgeActorError("bridge_image_unavailable", 503) from exc
    if len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise BridgeActorError("bridge_image_unavailable", 503)
    return data, item["mime"]
