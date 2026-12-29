"""Slack-first deletion of one already-mapped public channel message.

The account API checks room access. This broker never accepts a provider
address or credential from the caller. Slack's positive acknowledgement,
the Slack side of the link and the inbound delete outbox commit together.
"""

import re
from http.client import HTTPException

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError, SlackClientError

from community_chat import permissions
from integrations.models import (
    BridgeSyncState,
    CommunityBridgeChannel,
    CommunityBridgeDeletionRequest as Request,
    CommunityBridgeDeletionRequestStatus as Status,
    CommunityBridgeDelivery,
    CommunityBridgeIdentityLink,
    CommunityBridgeMessageLink,
    ExternalServiceConnection,
    SlackDmMirrorConversation,
)
from integrations.services import slack_chat_setup
from integrations.services.message_sync.configuration import user_app_id
from integrations.services.message_sync.scheduler import BudgetDeferred
from integrations.services.message_sync.slack_client import budgeted_client
from integrations.services.slack_member_access import _public_channel_response, enabled as member_sync_enabled
from integrations.services.slack_oauth_authority import (
    connection_slack_oauth_generation,
    current_slack_oauth_generation,
)

from . import member_audiences
from .deletion import (
    SlackDeletionError, SlackDeletionResult, _complete_request, _fail_request, _map_slack_error,
)
from .member_channels import member_channel_in_scope
from .store import ingest_inbound_event

_OPERATION = "channel_moderation_v1"


def _error(code, status, detail):
    return SlackDeletionError(code, http_status=status, detail=detail)


def check_room(channel, public_key):
    """Check current public mapping and any Members audience for this device."""
    unavailable = _error("slack_mirror_unavailable", 409, "The Slack message could not be verified.")
    if (
        not member_sync_enabled()
        or not member_channel_in_scope(channel.slack_workspace_id, channel.slack_channel_id)
        or channel.destination_platform != "buzz" or not channel.enabled or not channel.sync_deletes
        or channel.mirror_decision != "mirror" or channel.hold_reason
        or channel.slack_archived or channel.slack_deleted or channel.slack_visibility != "public"
        or channel.sync_paused_reason or channel.room_sync_pending
        or BridgeSyncState.objects.filter(public_channel=channel, status__in=("paused", "revoked")).exists()
        or SlackDmMirrorConversation.objects.filter(
            slack_workspace_id=channel.slack_workspace_id,
            slack_conversation_id=channel.slack_channel_id,
        ).exists()
    ):
        raise unavailable
    if channel.audience == "members":
        from integrations.services.slack_chat_catalog import _member_room_acknowledged

        keys = member_audiences.current_audience_keys(channel.slack_workspace_id, channel.slack_channel_id)
        if (not keys or public_key not in keys
                or _member_room_acknowledged(channel, member_audiences.audience_hash(keys)) != channel.destination_channel_id):
            raise unavailable
    elif channel.audience != "community":
        raise unavailable


def _target(link):
    channel = link.channel
    if (link.source_platform, link.destination_platform) == ("slack", "buzz"):
        room, event = link.destination_channel_id, link.destination_message_id
        source, ts = link.source_channel_id, link.source_message_id
    elif (link.source_platform, link.destination_platform) == ("buzz", "slack"):
        room, event = link.source_channel_id, link.source_message_id
        source, ts = link.destination_channel_id, link.destination_message_id
    else:
        return None
    if (channel.destination_platform != "buzz" or not room or room != channel.destination_channel_id
            or source != channel.slack_channel_id or not link.source_author_id
            or not isinstance(link.source_payload, dict) or link.source_payload.get("delivery_type", "create") != "create"
            or not re.fullmatch(r"[0-9a-f]{64}", event)
            or not re.fullmatch(r"[0-9]{1,20}\.[0-9]{1,9}", ts)
            or not member_channel_in_scope(channel.slack_workspace_id, source)):
        return None
    return dict(message_link_id=link.pk, slack_workspace_id=channel.slack_workspace_id,
                slack_channel_id=source, slack_message_id=ts, buzz_event_id=event)


def _slack_field(link):
    return "source_deleted_at" if link.source_platform == "slack" else "destination_deleted_at"


def has_confirmed_slack_deletion(*, user, link) -> bool:
    """Require a positive Slack receipt for this account and exact current pair."""
    target = _target(link)
    if not target or not getattr(link, _slack_field(link)):
        return False
    return Request.objects.filter(
        **target, user=user, status=Status.SUCCEEDED, completed_at__isnull=False,
        provider_response__operation=_OPERATION, provider_response__ok=True,
        provider_response__channel=target["slack_channel_id"],
        provider_response__origin=link.source_platform,
        provider_response__room=link.channel.destination_channel_id,
        provider_response__ts=target["slack_message_id"],
    ).exists()


def _reauthorize():
    return _error("slack_reauthorization_required", 409,
                  "Reconnect Slack with permission to delete messages.")


def _own_token(user, workspace, device_public_key):
    # Public moderation is independent of consent to import personal messages.
    # The caller holds User, the first lock in disconnect/token replacement.
    connection = ExternalServiceConnection.objects.select_for_update().filter(
        user=user, provider="slack", external_account_id=workspace,
        status__in=["connected", "syncing"],
    ).order_by("-updated_at", "-id").first()
    if (not connection or not connection.access_token
            or not isinstance(connection.provider_metadata, dict)
            or not isinstance(connection.scopes, list)
            or "chat:write" not in connection.scopes or "channels:read" not in connection.scopes
            or (connection.token_expires_at and connection.token_expires_at <= timezone.now())
            or connection_slack_oauth_generation(connection) != current_slack_oauth_generation(user.pk)):
        raise _reauthorize()
    metadata = connection.provider_metadata
    subject = metadata.get("authed_user")
    actor = subject.get("id") if isinstance(subject, dict) else None
    if metadata.get("token_source") != "authed_user" or not isinstance(actor, str) or not actor:
        raise _reauthorize()
    links = CommunityBridgeIdentityLink.objects.select_for_update()
    if not links.filter(
        user=user, slack_workspace_id=workspace, slack_user_id=actor, revoked_at__isnull=True,
    ).exists():
        # Only a dedicated, current delete grant can stand in for an absent
        # identity. It can never supersede a revoked, legacy or conflicting one.
        from integrations.services.slack_dm_mirror import SlackSetupError

        stamp = slack_chat_setup.moderation_stamp(user, workspace, actor, connection_slack_oauth_generation(connection))
        if metadata.get(slack_chat_setup.MODERATION_KEY) != stamp or connection.organization_id is not None:
            raise _reauthorize()
        conflict = _error("slack_moderation_unavailable", 409, "Check the Slack account linked to MLAI Chat.")
        if links.filter(
            Q(user=user) | Q(slack_user_id=actor) | Q(buzz_pubkey=device_public_key),
            slack_workspace_id=workspace,
        ).exists():
            raise conflict
        try:
            slack_chat_setup.check_moderation_owner(user, workspace, actor)
        except SlackSetupError:
            raise conflict from None
    return connection.access_token, actor, user_app_id()


def _delete_on_slack(user, device_public_key, target):
    workspace, channel, ts = (target["slack_workspace_id"], target["slack_channel_id"],
                              target["slack_message_id"])
    allowed = getattr(settings, "SLACK_CHAT_MODERATION_CHANNEL_IDS", [])
    delegated = isinstance(allowed, list) and channel in allowed
    if delegated:
        token = getattr(settings, "SLACK_CHAT_MODERATION_USER_TOKEN", "")
        actor = getattr(settings, "SLACK_CHAT_MODERATION_USER_ID", "")
        app = getattr(settings, "SLACK_CHAT_MODERATION_APP_ID", "")
    else:
        token, actor, app = _own_token(user, workspace, device_public_key)
    unavailable = _error("slack_moderation_unavailable", 503,
                         "Slack moderation is unavailable for this channel.")
    if (not token or not token.startswith(("xoxp-", "xoxe.xoxp-"))
            or not re.fullmatch(r"[UW][A-Z0-9]{1,99}", actor)
            or not re.fullmatch(r"A[A-Z0-9]{1,99}", app)):
        raise unavailable
    client = budgeted_client(WebClient(token=token, timeout=5, retry_handlers=[]),
                             workspace_id=workspace, app_id=app)
    try:
        identity = client.auth_test()
        if (not hasattr(identity, "get") or identity.get("ok") is not True or identity.get("team_id") != workspace
                or identity.get("user_id") != actor or identity.get("bot_id")):
            raise unavailable
        info = client.conversations_info(channel=channel)
        if (not hasattr(info, "get") or info.get("ok") is not True or not _public_channel_response(info, channel)
                or info["channel"].get("is_archived") is not False):
            raise unavailable
        _check_actor(user, device_public_key)
        response = client.chat_delete(channel=channel, ts=ts)
    except SlackApiError as exc:
        code = exc.response.get("error")
        if code == "message_not_found":
            # Lack of visibility is not a receipt for a previous successful write.
            raise _error("slack_delete_unconfirmed", 409,
                         "Slack could not confirm deletion of this message.") from None
        failure = _map_slack_error(code)
        if failure.code == "slack_reauthorization_required":
            raise (unavailable if delegated else _reauthorize()) from None
        raise failure from None
    except BudgetDeferred:
        raise _map_slack_error("ratelimited") from None
    except (SlackClientError, OSError, HTTPException, ValueError):
        raise _map_slack_error("slack_delete_failed") from None
    if (not hasattr(response, "get") or response.get("ok") is not True or response.get("channel") != channel
            or response.get("ts") != ts):
        raise _error("slack_delete_unconfirmed", 502, "Slack did not confirm deletion of this message.")
    return {"ok": True, "channel": channel, "ts": ts,
            "actor": actor, "delegated": delegated}


def _mirror_pending():
    return _error("slack_mirror_delete_pending", 503,
                  "Slack deleted the message. Try again to finish removing it from Chat.")


def _enqueue_mirror_removal(link):
    # Like a confirmed Roo removal this is a server command, not a synthesized
    # Slack callback. Never direct the bridge signer at a native user's event.
    key = f"moderated-slack-delete:{link.pk}:{link.destination_message_id}"
    result = ingest_inbound_event(
        source_platform="slack", receipt_key=key, source_channel_id=link.source_channel_id,
        event_type="moderated_slack_delete", raw_payload={"team_id": link.channel.slack_workspace_id},
        normalized_event={"delivery_type": "delete", "source_channel_id": link.source_channel_id,
                          "source_message_id": link.source_message_id,
                          "source_author_id": link.source_author_id, "text": "", "attachments": []},
    )
    if result["status"] == "enqueued":
        return
    if result["status"] == "duplicate" and CommunityBridgeDelivery.objects.filter(
            receipt_id=result["receipt_id"], channel=link.channel, source_platform="slack",
            source_channel_id=link.source_channel_id, source_message_id=link.source_message_id,
            target_platform="buzz", target_channel_id=link.destination_channel_id,
            delivery_type="delete").exclude(status="dead").exists():
        return
    raise _mirror_pending()


def _check_actor(user, device_public_key):
    current = permissions.verified_device_user(device_public_key)
    if not current or current.pk != user.pk or not permissions.can_delete_channel_messages(current):
        raise _error("message_delete_forbidden", 403, "You can't delete this message.")
    return current


def delete_moderated_slack_message(*, user, device_public_key, link, idempotency_key) -> SlackDeletionResult:
    """Delete only the linked Slack timestamp, retaining a content-free audit."""
    _check_actor(user, device_public_key)
    target = _target(link)
    changed = _error("slack_mapping_changed", 409, "The Slack channel mapping has changed.")
    if not target:
        raise changed
    intent = {"operation": _OPERATION, "room": link.channel.destination_channel_id, "origin": link.source_platform}
    request, _ = Request.objects.get_or_create(
        user=user, idempotency_key=idempotency_key,
        defaults={**target, "status": Status.PROCESSING, "provider_response": intent},
    )
    if (not isinstance(request.provider_response, dict)
            or any(request.provider_response.get(k) != v for k, v in intent.items())
            or any(getattr(request, key) != value for key, value in target.items())):
        raise _error("idempotency_conflict", 409, "This request key was already used.")

    # Keep device/role changes and concurrent clicks serialized. Only the first
    # click for a link can reach Slack, including across different request keys.
    with transaction.atomic():
        # Same User -> grant -> connection -> device -> membership -> state -> room
        # order as member delivery. Fence the acting account even with delegation.
        from community_chat.models import ChatRole
        from roo.models import PointsAdmin

        member_audiences._lock_authority({user.pk}, target["slack_workspace_id"], target["slack_channel_id"])
        for model in (ChatRole, PointsAdmin):
            list(model.objects.select_for_update().filter(user_id=user.pk).order_by("pk"))
        list(CommunityBridgeIdentityLink.objects.select_for_update().filter(user=user).order_by("pk"))
        BridgeSyncState.objects.select_for_update().filter(public_channel_id=link.channel_id).first()
        user = _check_actor(user, device_public_key)
        channel = CommunityBridgeChannel.objects.select_for_update().filter(pk=link.channel_id).first()
        current = CommunityBridgeMessageLink.objects.select_for_update().filter(
            pk=link.pk, channel=channel,
        ).first()
        if (not channel or not current
                or channel.audience != link.channel.audience
                or channel.audience_generation != link.channel.audience_generation
                or channel.destination_channel_id != link.channel.destination_channel_id
                or current.source_platform != link.source_platform
                or current.source_author_id != link.source_author_id):
            raise changed
        check_room(channel, device_public_key)
        current.channel = channel
        if _target(current) != target:
            raise changed
        request.refresh_from_db()
        failure = None
        if getattr(current, _slack_field(current)):
            if not has_confirmed_slack_deletion(user=user, link=current):
                raise _error("slack_delete_unconfirmed", 409,
                             "Slack deletion could not be confirmed for this account.")
            if request.status != Status.SUCCEEDED:
                _complete_request(request, status=Status.ALREADY_DELETED, provider_response=intent)
                request.status = Status.ALREADY_DELETED
        elif request.status == Status.FAILED:
            raise _error(request.error_code, 409, "Slack could not delete this message. Try again.")
        elif request.status != Status.PROCESSING:
            raise changed
        else:
            try:
                receipt = _delete_on_slack(user, device_public_key, target)
            except SlackDeletionError as exc:
                _fail_request(request, exc.code, intent)
                failure = exc
            else:
                field = _slack_field(current)
                setattr(current, field, timezone.now())
                current.save(update_fields=[field, "updated_at"])
                _complete_request(request, status=Status.SUCCEEDED, provider_response={**intent, **receipt})
                request.status = Status.SUCCEEDED
        if not failure and current.source_platform == "slack" and not current.destination_deleted_at:
            try:
                with transaction.atomic():
                    _enqueue_mirror_removal(current)
            except (SlackDeletionError, DatabaseError):
                # Preserve Slack proof so a retry only needs the outbox.
                failure = _mirror_pending()
    if failure:
        raise failure
    return SlackDeletionResult(request.pk, request.status)
