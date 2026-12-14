import hashlib
import json
import logging
import re
from datetime import timedelta
from typing import Optional
from functools import partial

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from integrations.models import (
    CommunityBridgeChannel,
    CommunityBridgeDelivery,
    CommunityBridgeDeliveryStatus,
    CommunityBridgeDeliveryType,
    CommunityBridgeMessageLink,
    CommunityBridgePlatform,
    CommunityBridgeReceipt,
    CommunityBridgeReceiptStatus,
)
from integrations.services.message_sync.delivery import guard_delivery, guard_current_delivery
from integrations.services.community_bridge.formatting import (
    emoji_to_slack_reaction,
    normalize_slack_files,
    normalize_slack_thread_references,
    reaction_object_id,
    sanitize_slack_message,
    slack_reaction_to_emoji,
)
from integrations.services.community_bridge.contracts import (
    BridgeAttachment,
    CanonicalBridgeEvent,
)


logger = logging.getLogger(__name__)

RETRY_DELAYS_SECONDS = [10, 30, 120, 300, 900]
PARENT_DEPENDENCY_RETRY_SECONDS = (10, 30, 120, 300, 900)

# Slack conversation types that may be mirrored: public channels ("channel")
# and private channels ("group"). Direct messages ("im") and group DMs
# ("mpim") are never bridgeable. A private channel still only mirrors once an
# operator has created its CommunityBridgeChannel mapping and pointed it at a
# private MLAI Chat channel — the mapping, not this set, is the access control.
BRIDGEABLE_SLACK_CHANNEL_TYPES = frozenset({"channel", "group"})
INACTIVE_CHANNEL_LIFECYCLE_EVENTS = frozenset({
    "channel_created", "channel_rename", "channel_archive", "channel_unarchive",
    "channel_deleted", "channel_id_changed",
})


_SLACK_RECEIPT_ID = re.compile(r"^[A-Z][A-Z0-9]{1,23}$")
_SLACK_RECEIPT_TS = re.compile(r"^[0-9]{1,20}\.[0-9]{1,9}$")
_SLACK_RECEIPT_REACTION = re.compile(r"^[a-z0-9_+\-]{1,64}$")


def _public_slack_receipt_key(payload, normalized):
    """A bounded source identity shared by bot/member app copies of an event.

    Callback event IDs identify one installation's envelope. Revision and event
    timestamps preserve later edits and reaction remove/re-add transitions.
    Bodies, actor names and client-provided dedupe hints never enter this key.
    """
    event = payload.get("event")
    if not isinstance(event, dict) or not normalized:
        return None
    workspace, channel = payload.get("team_id"), normalized.get("source_channel_id")
    if (not all(isinstance(value, str) and _SLACK_RECEIPT_ID.fullmatch(value) for value in (workspace, channel))
            or not workspace.startswith("T") or not channel.startswith("C")):
        return None
    operation = normalized.get("delivery_type")
    message_id = normalized.get("source_message_id")
    if operation in {CommunityBridgeDeliveryType.REACTION_ADD, CommunityBridgeDeliveryType.REACTION_REMOVE}:
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        target, revision = item.get("ts"), event.get("event_ts")
        reaction, user = event.get("reaction"), event.get("user")
        if (not all(isinstance(value, str) and _SLACK_RECEIPT_TS.fullmatch(value) for value in (target, revision))
                or not isinstance(reaction, str) or not _SLACK_RECEIPT_REACTION.fullmatch(reaction)
                or not isinstance(user, str) or not _SLACK_RECEIPT_ID.fullmatch(user) or user[0] not in {"U", "W"}):
            return None
        verb = "add" if operation == CommunityBridgeDeliveryType.REACTION_ADD else "remove"
        return f"slack:{workspace}:{channel}:{target}:reaction:{reaction}:{user}:{verb}:{revision}"
    if operation not in {CommunityBridgeDeliveryType.CREATE, CommunityBridgeDeliveryType.EDIT,
                         CommunityBridgeDeliveryType.DELETE}:
        return None
    if not isinstance(message_id, str) or not _SLACK_RECEIPT_TS.fullmatch(message_id):
        return None
    if operation == CommunityBridgeDeliveryType.CREATE:
        revision = message_id
        verb = "broadcast" if event.get("subtype") == "thread_broadcast" else "create"
    else:
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        edited = message.get("edited") if isinstance(message.get("edited"), dict) else {}
        revision = edited.get("ts") if operation == CommunityBridgeDeliveryType.EDIT else None
        revision = revision or event.get("event_ts") or event.get("ts")
        verb = str(operation)
    if not isinstance(revision, str) or not _SLACK_RECEIPT_TS.fullmatch(revision):
        return None
    return f"slack:{workspace}:{channel}:{message_id}:{verb}:{revision}"


def _public_receipt_identity_enabled(payload, normalized, *, public_source_verified):
    from integrations.services import slack_member_access
    from .member_channels import member_channel_in_scope

    event = payload.get("event") or {}
    app_ids = {value for value in (getattr(settings, "MESSAGE_SYNC_SLACK_APP_ID", ""),
                                   getattr(settings, "MESSAGE_SYNC_SLACK_USER_APP_ID", "")) if value}
    if (not normalized or not slack_member_access.enabled() or not isinstance(payload.get("api_app_id"), str)
            or payload.get("api_app_id") not in app_ids
            or not member_channel_in_scope(payload.get("team_id"), normalized.get("source_channel_id"))):
        return False
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    objects = (payload, event, item)
    if any(raw.get(key) for raw in objects for key in
           ("is_ext_shared_channel", "is_ext_shared", "is_ext_ws_shared", "is_external_shared", "is_shared",
            "is_org_shared", "is_pending_ext_shared", "pending_shared", "is_private", "is_mpim", "is_im")):
        return False
    if any(isinstance(raw.get("channel_type"), str) and raw["channel_type"] in {"group", "mpim", "im"}
           for raw in (event, item)):
        return False
    if public_source_verified is True or any(raw.get("channel_type") == "channel" for raw in (event, item)):
        return True
    # Reactions omit a conversation type in some documented envelopes. Only an
    # exact positively observed public mapping can supply that missing proof.
    return CommunityBridgeChannel.objects.filter(
        slack_workspace_id=payload.get("team_id"), slack_channel_id=normalized.get("source_channel_id"),
        destination_platform=CommunityBridgePlatform.BUZZ, slack_visibility="public",
        slack_seen_at__isnull=False, slack_archived=False, slack_deleted=False,
        mirror_decision="mirror", hold_reason="",
    ).exists()


def ingest_slack_event(payload: dict, *, public_source_verified=False, retired_bot_source=False) -> dict:
    from . import community_source
    payload = community_source.strip_untrusted(payload)
    event = dict(payload.get("event") or {})
    # The bot lifecycle lane is retired. Keep its callbacks out of message
    # receipts: create/rename carry a conversation object, not a channel ID.
    # Both inline callbacks and durable inbox processing share this boundary.
    if event.get("type") in INACTIVE_CHANNEL_LIFECYCLE_EVENTS:
        return {"status": "ignored", "reason": "channel_lifecycle_inactive"}
    normalized = _normalize_slack_event(payload)
    normalized_payload = normalized or {}
    raw_ts, ignore_detail = _slack_ignored_message_evidence(payload) if normalized is None else ("", "")
    receipt_key = str(payload.get("event_id") or "").strip()
    if _public_receipt_identity_enabled(payload, normalized, public_source_verified=public_source_verified):
        receipt_key = _public_slack_receipt_key(payload, normalized) or receipt_key
    if retired_bot_source:
        # This policy receipt cannot reserve the shared public content key.
        receipt_key = "source-retired:" + hashlib.sha256(json.dumps([
            payload.get("team_id"), payload.get("api_app_id"), payload.get("event_id"), receipt_key,
        ], separators=(",", ":")).encode()).hexdigest()
    source_channel_id = str(event.get("channel") or normalized_payload.get("source_channel_id") or "").strip()
    event_type = str(event.get("subtype") or event.get("type") or "").strip() or "message"
    return ingest_inbound_event(
        source_platform=CommunityBridgePlatform.SLACK,
        receipt_key=receipt_key,
        source_channel_id=source_channel_id,
        event_type=event_type,
        normalized_event=normalized_payload or None,
        raw_payload=payload, raw_source_message_id=raw_ts, ignore_detail=ignore_detail,
        retired_bot_source=retired_bot_source,
    )


def _slack_ignored_message_evidence(payload) -> tuple[str, str]:
    event = payload.get("event") or {}
    if event.get("type") != "message":
        return "", ""
    subtype = str(event.get("subtype") or "")
    if subtype == "message_changed":
        message = event.get("message") or {}
        ts = message.get("ts")
    elif subtype == "message_deleted":
        message = event.get("previous_message") or {}
        ts = event.get("deleted_ts") or message.get("ts")
    else:
        message = event
        ts = event.get("ts")
    author = message.get("user")
    if event.get("channel_type") not in BRIDGEABLE_SLACK_CHANNEL_TYPES:
        detail = "channel_type"
    elif event.get("is_ext_shared_channel") or event.get("is_shared"):
        detail = "shared_channel"
    elif event.get("hidden") and subtype not in {"message_changed", "message_deleted"}:
        detail = "hidden"
    elif author and author == getattr(settings, "SLACK_BRIDGE_BOT_USER_ID", ""):
        detail = "bridge_echo"
    elif subtype in {"", "bot_message", "thread_broadcast"} and not author:
        detail = "userless_bot" if subtype == "bot_message" or event.get("bot_id") else "missing_user"
    elif subtype in {"message_changed", "message_deleted"} and not author:
        detail = "missing_user"
    else:
        detail = "subtype:" + re.sub(r"[^a-z0-9_]", "_", subtype.lower())[:40]
    return str(ts or "")[:100], detail


def ingest_discord_event(
    *,
    receipt_key: str,
    source_channel_id: str,
    event_type: str,
    normalized_event: Optional[dict],
    raw_payload: Optional[dict] = None,
) -> dict:
    return ingest_inbound_event(
        source_platform=CommunityBridgePlatform.DISCORD,
        receipt_key=receipt_key,
        source_channel_id=source_channel_id,
        event_type=event_type,
        normalized_event=normalized_event,
        raw_payload=raw_payload or {},
    )


@transaction.atomic
def enqueue_boost_mirror_removal(admission) -> dict:
    """Queue the Chat removal of one rejected boost whose Slack root is gone."""
    if (
        admission.status not in {"insufficient_points", "member_unlinked"}
        or admission.channel_id != settings.ROO_LINK_LOVE_SLACK_CHANNEL_ID
    ):
        return {"status": "not_rejected_boost"}
    channel = CommunityBridgeChannel.objects.select_for_update().filter(
        slack_workspace_id=admission.workspace_id,
        slack_channel_id=admission.channel_id,
        destination_platform=CommunityBridgePlatform.BUZZ,
        enabled=True,
        sync_deletes=True,
        slack_visibility="public",
        slack_archived=False,
        slack_deleted=False,
        mirror_decision="mirror",
        hold_reason="",
    ).first()
    if channel is None:
        return {"status": "no_active_mirror"}

    key = f"roo-boost-removal:{admission.pk}:{channel.pk}"
    return ingest_inbound_event(
        source_platform=CommunityBridgePlatform.SLACK,
        receipt_key=key,
        source_channel_id=channel.slack_channel_id,
        event_type="roo_boost_removal",
        raw_payload={"team_id": channel.slack_workspace_id, "boost_admission_id": admission.pk},
        normalized_event={
            "delivery_type": CommunityBridgeDeliveryType.DELETE,
            "source_channel_id": channel.slack_channel_id,
            "source_message_id": admission.root_message_ts,
            "source_author_id": admission.poster_slack_id,
            "text": "",
            "attachments": [],
        },
    )


@transaction.atomic
def ingest_inbound_event(
    *,
    source_platform: str,
    receipt_key: str,
    source_channel_id: str,
    event_type: str,
    normalized_event: Optional[dict],
    raw_payload: dict,
    raw_source_message_id: str = "",
    ignore_detail: str = "",
    retired_bot_source: bool = False,
) -> dict:
    from .community_source import strip_untrusted
    raw_payload = strip_untrusted(raw_payload or {})
    normalized_receipt_key = str(receipt_key or "").strip()
    if not normalized_receipt_key:
        return {"status": "ignored", "reason": "missing_receipt_key"}

    normalized_channel_id = str(source_channel_id or "").strip()
    channel = _get_enabled_channel(source_platform=source_platform, channel_id=normalized_channel_id)

    if source_platform == "slack":
        from . import community_source
        policy = community_source.retirement_policy(channel, raw_payload)
        # Source retirement is decided twice under the ordered callback fence,
        # including after this Channel lock and any inferred JOIN. The internal
        # argument never grants authority or reserves an active source's key.
        if policy == "hold" or (retired_bot_source and policy != "retire"):
            return {"status": "community_source_pending"}
        if policy == "retire" and not retired_bot_source:
            return {"status": "community_source_pending"}
        event = raw_payload.get("event")
        # Check the current mapping under its lock, including on history pages.
        if normalized_event and _text_file_share(event) and not (
            community_source.public_room(channel)
            and channel.slack_workspace_id == raw_payload.get("team_id")
            and channel.slack_channel_id == event.get("channel")
            and (event.get("subtype") != "message_changed"
                 or _file_caption_target(channel, normalized_event))
        ):
            normalized_event = None
            ignore_detail = "unverified_file_caption"
        if (
            isinstance(event, dict)
            and event.get("subtype") == "message_deleted"
            and normalized_event
            and normalized_event.get("delivery_type") == CommunityBridgeDeliveryType.DELETE
            and (not normalized_event.get("source_author_id") or not event.get("channel_type"))
        ):
            if (
                channel is None
                or channel.slack_workspace_id != raw_payload.get("team_id")
                or channel.slack_visibility != "public"
                or channel.slack_archived
                or channel.slack_deleted
                or channel.mirror_decision != "mirror"
                or channel.hold_reason
                or channel.destination_platform != CommunityBridgePlatform.BUZZ
            ):
                normalized_event = None
                ignore_detail = "unverified_public_deletion"

    if normalized_event:
        try:
            normalized_event = _canonicalize_event(
                receipt_key=normalized_receipt_key,
                source_platform=source_platform,
                source_channel_id=normalized_channel_id,
                normalized_event=normalized_event,
            )
        except (TypeError, ValueError) as exc:
            logger.warning(
                "community_bridge_invalid_canonical_event platform=%s receipt_key=%s error=%s",
                source_platform,
                normalized_receipt_key,
                exc,
            )
            normalized_event = None

    if (channel is not None and channel.audience == "members" and source_platform == "slack"
            and normalized_event and normalized_event["delivery_type"] in {"reaction_add", "reaction_remove"}):
        # Only new Members source identities use canonical approved spelling.
        # The Channel lock is held; raw callback/receipt evidence stays intact,
        # and no existing frozen command or Community/private ID is rewritten.
        normalized_event = {
            **normalized_event,
            "source_message_id": reaction_object_id(
                message_id=normalized_event["source_parent_message_id"],
                reaction=emoji_to_slack_reaction(normalized_event["text"]),
                author_id=normalized_event["source_author_id"],
            ),
        }

    duplicate = False
    try:
        with transaction.atomic():
            receipt = CommunityBridgeReceipt.objects.create(
                channel=channel,
                platform=source_platform,
                receipt_key=normalized_receipt_key,
                event_type=str(event_type or "").strip(),
                source_channel_id=normalized_channel_id,
                source_message_id=str(
                    (normalized_event or {}).get("source_message_id")
                    or raw_source_message_id
                    or ""
                ).strip()[:100],
                source_parent_message_id=str(
                    (normalized_event or {}).get("source_parent_message_id") or ""
                ).strip(),
                status=CommunityBridgeReceiptStatus.ACCEPTED,
                payload=raw_payload or {},
            )
    except IntegrityError:
        existing = CommunityBridgeReceipt.objects.select_for_update().filter(
            platform=source_platform,
            receipt_key=normalized_receipt_key,
        ).first()
        if (
            existing is not None
            and existing.status == CommunityBridgeReceiptStatus.ACCEPTED
            and existing.source_channel_id == normalized_channel_id
            and not CommunityBridgeDelivery.objects.filter(receipt=existing).exists()
        ):
            # Recover an orphan left by the old receipt-before-outbox flow.
            # Enqueued/completed/ignored receipts remain ordinary duplicates.
            receipt = existing
        else:
            receipt = existing
            duplicate = True

    source_echo = source_superseded = False
    if channel is not None and source_platform == CommunityBridgePlatform.SLACK:
        from .observability import public_route
        public_route(channel)
        from . import community_source
        if normalized_event:
            from .public_echo import is_public_slack_echo, newer_reaction_observed
            source_superseded = newer_reaction_observed(channel, raw_payload or {})
            source_echo = is_public_slack_echo(channel, normalized_event, raw_payload or {})
    if duplicate:
        return {"status": "duplicate", "receipt_id": receipt.id if receipt else None,
                "receipt_key": normalized_receipt_key}

    if channel is None:
        return _mark_receipt_ignored(receipt, reason="unmapped_channel")

    if retired_bot_source:
        return _mark_receipt_ignored(receipt, reason=(
            "bot_source_retired" if raw_payload.get("api_app_id") == getattr(settings, "MESSAGE_SYNC_SLACK_APP_ID", "")
            else "member_source_no_reader"))
    if not normalized_event:
        return _mark_receipt_ignored(receipt, reason="unsupported_or_ignored_event", detail=ignore_detail)
    if source_superseded:
        return _mark_receipt_ignored(receipt, reason="superseded_member_reaction")
    if source_echo:
        result = _mark_receipt_ignored(receipt, reason="member_slack_echo")
        from .observability import echo
        echo(channel, receipt.id, normalized_event.get("delivery_type"))
        return result

    if (
        normalized_event["delivery_type"] == CommunityBridgeDeliveryType.EDIT
        and not channel.sync_edits
    ):
        return _mark_receipt_ignored(receipt, reason="edit_sync_disabled")
    if (
        normalized_event["delivery_type"] == CommunityBridgeDeliveryType.DELETE
        and not channel.sync_deletes
    ):
        return _mark_receipt_ignored(receipt, reason="delete_sync_disabled")
    if (
        normalized_event["delivery_type"]
        not in {
            CommunityBridgeDeliveryType.REACTION_ADD,
            CommunityBridgeDeliveryType.REACTION_REMOVE,
        }
        and normalized_event.get("source_parent_message_id")
        and not channel.sync_replies
    ):
        return _mark_receipt_ignored(receipt, reason="reply_sync_disabled")

    target_platform = _target_platform(channel=channel, source_platform=source_platform)
    if source_platform == "buzz" and target_platform == "slack":
        from .community_delivery import ENQUEUE, enqueue_marker
        from .native_mentions import route_public_roo_mention

        if normalized_event["delivery_type"] == CommunityBridgeDeliveryType.CREATE:
            normalized_event = route_public_roo_mention(channel, normalized_event, raw_payload.get("tags") or [])

        marker = enqueue_marker(channel, normalized_event)
        if marker is not None:
            normalized_event = {**normalized_event, ENQUEUE: marker}
    if (
        source_platform == CommunityBridgePlatform.SLACK
        and target_platform == CommunityBridgePlatform.BUZZ
        and normalized_event["delivery_type"] == CommunityBridgeDeliveryType.CREATE
        and _public_source_already_created(channel, normalized_event)
    ):
        return _mark_receipt_ignored(receipt, reason="duplicate_source_message")
    if (
        normalized_event["delivery_type"]
        in {
            CommunityBridgeDeliveryType.REACTION_ADD,
            CommunityBridgeDeliveryType.REACTION_REMOVE,
        }
        and CommunityBridgePlatform.BUZZ
        not in {source_platform, target_platform}
    ):
        return _mark_receipt_ignored(receipt, reason="reaction_sync_unsupported")

    if (source_platform == "slack" and normalized_event["delivery_type"] == CommunityBridgeDeliveryType.REACTION_ADD
            and (normalized_event.get("metadata") or {}).get("slack_reaction") in {"white_check_mark", "heavy_check_mark"}):
        from .community_source import authenticated_role

        # A historical reaction snapshot can repair the display, but cannot
        # authorize points. This flag is set after provider data is normalized.
        normalized_event["signed_slack_reaction"] = authenticated_role(raw_payload) in {"members", "bot"}

    delivery = CommunityBridgeDelivery.objects.create(
        channel=channel,
        receipt=receipt,
        target_platform=target_platform,
        source_platform=source_platform,
        delivery_type=normalized_event["delivery_type"],
        status=CommunityBridgeDeliveryStatus.PENDING,
        source_event_key=normalized_receipt_key,
        source_revision=_source_revision(raw_payload) if source_platform == CommunityBridgePlatform.SLACK else "",
        source_channel_id=normalized_channel_id,
        source_message_id=str(normalized_event.get("source_message_id") or "").strip(),
        source_parent_message_id=str(normalized_event.get("source_parent_message_id") or "").strip(),
        target_channel_id=_channel_id_for_platform(channel=channel, platform=target_platform),
        payload=normalized_event,
        available_at=timezone.now(),
    )
    receipt.status = CommunityBridgeReceiptStatus.ENQUEUED
    receipt.queued_delivery_count = 1
    receipt.processed_at = timezone.now()
    receipt.save(update_fields=["status", "queued_delivery_count", "processed_at", "updated_at"])
    return {
        "status": "enqueued",
        "receipt_id": receipt.id,
        "delivery_id": delivery.id,
        "target_platform": target_platform,
    }


def freeze_buzz_delivery(*, delivery_id: int, envelope: dict) -> dict:
    """Persist the first public adapter request before an uncertain network send.

    Keep this checkpoint in the existing public outbox payload so the loss fix
    can ship independently of the new scheduler schema. Normalizers construct
    this payload themselves; provider input cannot populate the reserved key.
    """
    with transaction.atomic():
        delivery = CommunityBridgeDelivery.objects.select_for_update().get(id=delivery_id)
        guard_delivery(delivery)
        if delivery.target_platform != CommunityBridgePlatform.BUZZ:
            raise ValueError("Only public Buzz deliveries use this checkpoint")
        payload = dict(delivery.payload or {})
        existing = delivery.canonical_envelope or payload.get("_buzz_envelope_v1")
        if existing is not None:
            if not isinstance(existing, dict) or not existing:
                raise ValueError("Invalid durable Buzz envelope")
            if not delivery.canonical_envelope:
                delivery.canonical_envelope = dict(existing)
                delivery.save(update_fields=["canonical_envelope", "updated_at"])
            return dict(existing)
        if str(envelope.get("delivery_id")) != str(delivery.id):
            raise ValueError("Buzz envelope does not match its delivery")
        payload["_buzz_envelope_v1"] = dict(envelope)
        delivery.payload = payload
        delivery.canonical_envelope = dict(envelope)
        delivery.save(update_fields=["payload", "canonical_envelope", "updated_at"])
        return dict(envelope)


def claim_ready_deliveries(limit: int = 10) -> list[dict]:
    if getattr(settings, "MESSAGE_SYNC_ENABLED", False):
        from integrations.services.message_sync.delivery import claim_public, recover_public_leases
        recover_public_leases()
        reset_stale_processing_deliveries()
        return claim_public(limit)
    now = timezone.now()
    items = []
    with transaction.atomic():
        queryset = (
            CommunityBridgeDelivery.objects.select_related("channel")
            .filter(
                status__in=[
                    CommunityBridgeDeliveryStatus.PENDING,
                    CommunityBridgeDeliveryStatus.WAITING_FOR_PARENT,
                    CommunityBridgeDeliveryStatus.FAILED,
                ],
                available_at__lte=now,
            )
            .filter(attempts__lt=F("max_attempts"))
            .order_by("available_at", "id")
        )
        if connection.features.has_select_for_update_skip_locked:
            queryset = queryset.select_for_update(skip_locked=True)
        else:
            queryset = queryset.select_for_update()
        deliveries = list(queryset[: max(1, int(limit or 1))])
        for delivery in deliveries:
            delivery.status = CommunityBridgeDeliveryStatus.PROCESSING
            delivery.locked_at = now
            delivery.attempts = int(delivery.attempts or 0) + 1
            delivery.save(update_fields=["status", "locked_at", "attempts", "updated_at"])
            items.append(_serialize_delivery(delivery))
    return items


def resolve_message_link(
    *,
    source_platform: str,
    source_channel_id: str,
    source_message_id: str,
    destination_platform: str,
) -> Optional[dict]:
    link = CommunityBridgeMessageLink.objects.filter(
        source_platform=source_platform,
        source_channel_id=str(source_channel_id or "").strip(),
        source_message_id=str(source_message_id or "").strip(),
        destination_platform=destination_platform,
    ).first()
    if not link:
        return None
    return {
        "id": link.id,
        "destination_channel_id": link.destination_channel_id,
        "destination_message_id": link.destination_message_id,
        "destination_parent_message_id": link.destination_parent_message_id,
        "source_author_id": link.source_author_id,
        "source_payload": link.source_payload or {},
        "destination_payload": link.destination_payload or {},
    }


def resolve_mapped_message(
    *,
    source_platform: str,
    source_channel_id: str,
    source_message_id: str,
    destination_platform: str,
) -> Optional[dict]:
    """Resolve a target whether the current object began here or was mirrored here."""

    direct = resolve_message_link(
        source_platform=source_platform,
        source_channel_id=source_channel_id,
        source_message_id=source_message_id,
        destination_platform=destination_platform,
    )
    if direct:
        return direct

    reverse = CommunityBridgeMessageLink.objects.filter(
        source_platform=destination_platform,
        destination_platform=source_platform,
        destination_channel_id=str(source_channel_id or "").strip(),
        destination_message_id=str(source_message_id or "").strip(),
    ).first()
    if not reverse:
        return None
    return {
        "id": reverse.id,
        "destination_channel_id": reverse.source_channel_id,
        "destination_message_id": reverse.source_message_id,
        "destination_parent_message_id": reverse.source_parent_message_id,
        "source_payload": reverse.destination_payload or {},
        "destination_payload": reverse.source_payload or {},
    }


def complete_create_delivery(
    *,
    delivery_id: int,
    destination_message_id: str,
    destination_channel_id: str,
    destination_parent_message_id: str = "",
    destination_payload: Optional[dict] = None,
    mark_completed: bool = True,
) -> None:
    """Record the destination before any dependent work, then optionally finish."""
    with transaction.atomic():
        delivery = CommunityBridgeDelivery.objects.select_for_update(of=("self",)).select_related("channel").get(id=delivery_id)
        guard_delivery(delivery)
        payload = dict(delivery.payload or {})
        destination_payload = dict(destination_payload or {})
        existing_link = (
            CommunityBridgeMessageLink.objects.select_for_update()
            .filter(
                source_platform=delivery.source_platform,
                source_channel_id=delivery.source_channel_id,
                source_message_id=delivery.source_message_id,
                destination_platform=delivery.target_platform,
            )
            .first()
        )
        if delivery.target_platform == CommunityBridgePlatform.SLACK:
            from .member_delivery import MEMBER_STAMP

            from .community_delivery import MEMBER_STAMP as COMMUNITY_STAMP

            command = payload.get(MEMBER_STAMP)
            community_command = payload.get(COMMUNITY_STAMP)
            if command is not None and community_command is not None:
                raise ValueError("Conflicting bridge poster evidence")
            if community_command is not None:
                if delivery.channel.audience != "community":
                    raise ValueError("Community command cannot authorize Members")
                command = community_command
            expected_poster = (
                command.get("actor") if isinstance(command, dict) else {"kind": "bot"}
            )
            if delivery.channel.audience == "members" and (
                not isinstance(expected_poster, dict)
                or expected_poster.get("kind") != "member"
            ):
                raise ValueError("Missing Members poster evidence")
            supplied = destination_payload.get("poster", expected_poster)
            if supplied != expected_poster:
                raise ValueError("Conflicting Slack poster evidence")
            destination_payload["poster"] = supplied
            previous = (
                (existing_link.destination_payload or {}).get("poster")
                if existing_link
                else None
            )
            if previous is not None and previous != supplied:
                raise ValueError("Conflicting Slack poster evidence")
            if existing_link is not None and (
                existing_link.destination_message_id != str(destination_message_id)
                or existing_link.destination_channel_id != str(destination_channel_id)
            ):
                raise ValueError("Conflicting Slack destination evidence")
        CommunityBridgeMessageLink.objects.update_or_create(
            source_platform=delivery.source_platform,
            source_channel_id=delivery.source_channel_id,
            source_message_id=delivery.source_message_id,
            destination_platform=delivery.target_platform,
            defaults={
                "channel": delivery.channel,
                "source_parent_message_id": delivery.source_parent_message_id,
                "source_author_id": str(payload.get("source_author_id") or "").strip(),
                "destination_channel_id": str(destination_channel_id or "").strip(),
                "destination_message_id": str(destination_message_id or "").strip(),
                "destination_parent_message_id": str(
                    destination_parent_message_id or ""
                ).strip(),
                "source_payload": payload,
                "destination_payload": destination_payload or {},
                "source_deleted_at": None,
                "destination_deleted_at": None,
            },
        )
        if not mark_completed:
            return
        if (delivery.delivery_type == CommunityBridgeDeliveryType.REACTION_ADD
                and delivery.status != CommunityBridgeDeliveryStatus.COMPLETED
                and destination_channel_id == delivery.target_channel_id):
            from roo.points_reactions import approval_tick, approve_mirrored_reaction

            if approval_tick(payload.get("text")):
                approve_mirrored_reaction(delivery, destination_parent_message_id)
        delivery.lease_token = None
        delivery.lease_expires_at = None
        delivery.status = CommunityBridgeDeliveryStatus.COMPLETED
        delivery.completed_at = timezone.now()
        delivery.locked_at = None
        delivery.last_error = ""
        delivery.save(update_fields=["lease_token", "lease_expires_at", "status", "completed_at", "locked_at", "last_error", "updated_at"])
        _wake_waiting_child_deliveries(delivery)
        from integrations.services.message_sync.read_activity import record_public_delivery
        transaction.on_commit(partial(record_public_delivery, delivery.id), robust=True)


def complete_delivery(*, delivery_id: int, wake_waiting_children: bool = False) -> None:
    """Finish delivery without rewriting a previously checkpointed message link."""
    with transaction.atomic():
        guard_delivery(CommunityBridgeDelivery.objects.select_for_update().get(id=delivery_id))
        CommunityBridgeDelivery.objects.filter(id=delivery_id).update(
            lease_token=None, lease_expires_at=None,
            status=CommunityBridgeDeliveryStatus.COMPLETED,
            completed_at=timezone.now(),
            locked_at=None,
            last_error="",
            updated_at=timezone.now(),
        )
        if wake_waiting_children:
            _wake_waiting_child_deliveries(CommunityBridgeDelivery.objects.get(id=delivery_id))
        from integrations.services.message_sync.read_activity import record_public_delivery
        transaction.on_commit(partial(record_public_delivery, delivery_id), robust=True)


@transaction.atomic
def mark_link_deleted(
    *,
    source_platform: str,
    source_channel_id: str,
    source_message_id: str,
    destination_platform: str,
) -> None:
    guard_current_delivery()
    timestamp = timezone.now()
    CommunityBridgeMessageLink.objects.filter(
        source_platform=source_platform,
        source_channel_id=str(source_channel_id or "").strip(),
        source_message_id=str(source_message_id or "").strip(),
        destination_platform=destination_platform,
    ).update(source_deleted_at=timestamp, destination_deleted_at=timestamp, updated_at=timestamp)


@transaction.atomic
def mark_delivery_retry(*, delivery_id: int, error_text: str, permanent: bool = False) -> None:
    delivery = CommunityBridgeDelivery.objects.select_for_update().filter(id=delivery_id).first()
    if not delivery:
        return
    guard_delivery(delivery)
    now = timezone.now()
    error_message = str(error_text or "").strip()
    durable = bool(getattr(settings, "MESSAGE_SYNC_ENABLED", False))
    if permanent or (not durable and int(delivery.attempts or 0) >= int(delivery.max_attempts or 0)):
        delivery.status = CommunityBridgeDeliveryStatus.DEAD
        delivery.available_at = now
    else:
        delivery.status = CommunityBridgeDeliveryStatus.FAILED
        backoff = RETRY_DELAYS_SECONDS[min(max(int(delivery.attempts or 1) - 1, 0), len(RETRY_DELAYS_SECONDS) - 1)]
        delivery.available_at = now + timedelta(seconds=backoff)
    delivery.locked_at = None
    delivery.lease_token = None
    delivery.lease_expires_at = None
    delivery.last_error = error_message[:2000]
    delivery.save(update_fields=["status", "available_at", "locked_at", "lease_token", "lease_expires_at", "last_error", "updated_at"])


def defer_delivery(*, delivery_id: int, retry_after: int, reason: str = "provider_budget_deferred") -> None:
    """Quota waits do not consume a provider failure or lose a queued message.

    `reason` is the closed hold code (for example a missing bot reader or a
    legacy hold); only a real provider budget wait keeps the default. The
    allowlist is shared with the send log so stored and logged codes match.
    """
    from .observability import HOLD_REASONS

    if reason not in HOLD_REASONS:
        reason = "provider_budget_deferred"
    with transaction.atomic():
        from integrations.services.message_sync.delivery import refund_current_delivery_turn
        refund_current_delivery_turn()
        row = CommunityBridgeDelivery.objects.select_for_update().get(pk=delivery_id)
        guard_delivery(row)
        if row.status != CommunityBridgeDeliveryStatus.PROCESSING:
            return
        row.status = CommunityBridgeDeliveryStatus.PENDING
        row.attempts = max(0, row.attempts - 1)
        row.available_at = timezone.now() + timedelta(seconds=max(1, retry_after))
        row.locked_at = None
        row.last_error = reason
        row.lease_token = None
        row.lease_expires_at = None
        row.save(update_fields=["lease_token", "lease_expires_at", "status", "attempts", "available_at", "locked_at", "last_error", "updated_at"])


@transaction.atomic
def mark_delivery_waiting_for_parent(
    *, delivery_id: int, parent_message_id: str
) -> None:
    """Park a delivery until its source parent has a destination mapping.

    Dependency waits are deliberately separate from provider retries: no Slack,
    Discord, or Buzz request has happened yet, so waiting must not consume the
    delivery's bounded provider-attempt budget.
    """

    delivery = CommunityBridgeDelivery.objects.select_for_update().filter(id=delivery_id).first()
    if not delivery:
        return
    guard_delivery(delivery)

    now = timezone.now()
    if (delivery.source_platform == 'slack' and delivery.target_platform == 'buzz'
            and delivery.delivery_type in {'edit','delete','reaction_remove'}
            and str(parent_message_id) == delivery.source_message_id
            and not CommunityBridgeMessageLink.objects.filter(source_platform='slack',
                source_channel_id=delivery.source_channel_id,source_message_id=delivery.source_message_id,
                destination_platform='buzz').exists()
            and CommunityBridgeMessageLink.objects.filter(channel_id=delivery.channel_id,source_platform='buzz',
                destination_platform='slack',destination_channel_id=delivery.source_channel_id,
                destination_message_id=delivery.source_message_id).exists()):
        delivery.status = CommunityBridgeDeliveryStatus.DEAD
        delivery.lease_token = None
        delivery.lease_expires_at = None
        delivery.locked_at = None
        delivery.last_error = 'reverse_origin_mutation_unsupported'
        delivery.save(update_fields=('status','lease_token','lease_expires_at','locked_at','last_error','updated_at'))
        return
    # The worker's lookup happened before this row lock. Parent completion may
    # already have skipped the still-processing child, so recheck before parking.
    parent_link = resolve_mapped_message(
        source_platform=delivery.source_platform,
        source_channel_id=delivery.source_channel_id,
        source_message_id=str(parent_message_id or "").strip(),
        destination_platform=delivery.target_platform,
    )
    if parent_link and str(parent_link.get("destination_message_id") or "").strip():
        delivery.status = CommunityBridgeDeliveryStatus.PENDING
        delivery.attempts = max(0, int(delivery.attempts or 0) - 1)
        delivery.available_at = now
        delivery.locked_at = None
        delivery.lease_token = None
        delivery.lease_expires_at = None
        delivery.last_error = ""
        delivery.save(update_fields=[
            "status", "attempts", "available_at", "locked_at", "lease_token",
            "lease_expires_at", "last_error", "updated_at",
        ])
        return

    first_seen = delivery.dependency_first_seen_at or now
    previous = int(delivery.dependency_attempts or 0)
    if getattr(settings, "COMMUNITY_BRIDGE_DEPENDENCY_VERDICTS_ENABLED", False):
        from .dependencies import classify_missing_dependency, apply_dependency_verdict
        verdict = classify_missing_dependency(delivery, parent_message_id, first_seen=first_seen, now=now)
        if verdict.action != "wait":
            apply_dependency_verdict(delivery, verdict, dependency_id=parent_message_id, first_seen=first_seen, now=now, claimed=True)
            return

    dependency_attempts = min(int(delivery.dependency_attempts or 0) + 1, 32_767)
    max_age_seconds = max(
        1,
        int(
            getattr(
                settings,
                "COMMUNITY_BRIDGE_PARENT_DEPENDENCY_MAX_AGE_SECONDS",
                3600,
            )
            or 3600
        ),
    )
    max_attempts = max(
        1,
        int(
            getattr(
                settings,
                "COMMUNITY_BRIDGE_PARENT_DEPENDENCY_MAX_ATTEMPTS",
                360,
            )
            or 360
        ),
    )
    expired = not getattr(settings, "MESSAGE_SYNC_ENABLED", False) and (
        dependency_attempts >= max_attempts
        or (now - first_seen).total_seconds() >= max_age_seconds
    )

    delivery.status = (
        CommunityBridgeDeliveryStatus.DEAD
        if expired
        else CommunityBridgeDeliveryStatus.WAITING_FOR_PARENT
    )
    delivery.attempts = max(0, int(delivery.attempts or 0) - 1)
    delivery.dependency_attempts = dependency_attempts
    delivery.dependency_first_seen_at = first_seen
    # Parent completion wakes these rows immediately. Timed checks are only a
    # recovery backstop for missing parents; repeated ten-second checks must not
    # crowd out ready messages.
    retry_seconds = PARENT_DEPENDENCY_RETRY_SECONDS[
        min(dependency_attempts - 1, len(PARENT_DEPENDENCY_RETRY_SECONDS) - 1)
    ]
    delivery.available_at = now if expired else now + timedelta(seconds=retry_seconds)
    delivery.locked_at = None
    delivery.lease_token = None
    delivery.lease_expires_at = None
    delivery.last_error = (
        f"parent_mapping_timeout:{str(parent_message_id or '').strip()}"
        if expired
        else f"parent_mapping_pending:{str(parent_message_id or '').strip()}"
    )
    delivery.save(
        update_fields=[
            "status",
            "attempts",
            "dependency_attempts",
            "dependency_first_seen_at",
            "available_at",
            "locked_at",
            "lease_token",
            "lease_expires_at",
            "last_error",
            "updated_at",
        ]
    )
    if previous == 0 and not expired:
        logger.info("community_bridge_waiting_for_parent delivery_id=%s parent_message_id=%s", delivery.pk, parent_message_id)


def _wake_waiting_child_deliveries(parent: CommunityBridgeDelivery) -> int:
    """Make children immediately eligible after their parent link is committed."""

    now = timezone.now()
    children = CommunityBridgeDelivery.objects.filter(
        channel=parent.channel,
        source_platform=parent.source_platform,
        source_channel_id=parent.source_channel_id,
        target_platform=parent.target_platform,
        status__in=[
            CommunityBridgeDeliveryStatus.PROCESSING,
            CommunityBridgeDeliveryStatus.WAITING_FOR_PARENT,
        ],
    ).filter(
        Q(source_parent_message_id=parent.source_message_id)
        | Q(source_message_id=parent.source_message_id, delivery_type__in=[
            CommunityBridgeDeliveryType.EDIT, CommunityBridgeDeliveryType.DELETE,
            CommunityBridgeDeliveryType.REACTION_REMOVE,
        ])
    )
    # A status-filtered UPDATE can skip a child still visible as processing,
    # even while that child's transaction is parking it. Lock both states first:
    # once the park commits, the next statement sees its waiting status. A child
    # still doing provider work keeps its claim and is never woken prematurely.
    child_ids = list(
        children.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True)
    )
    if not child_ids:
        return 0
    return CommunityBridgeDelivery.objects.filter(
        pk__in=child_ids,
        status=CommunityBridgeDeliveryStatus.WAITING_FOR_PARENT,
    ).update(
        status=CommunityBridgeDeliveryStatus.PENDING,
        available_at=now,
        locked_at=None,
        last_error="",
        updated_at=now,
    )


def reset_stale_processing_deliveries(max_age_seconds: int = 300) -> int:
    cutoff = timezone.now() - timedelta(seconds=max(1, int(max_age_seconds or 300)))
    return CommunityBridgeDelivery.objects.filter(
        status=CommunityBridgeDeliveryStatus.PROCESSING,
        locked_at__lt=cutoff,
    ).update(
        status=CommunityBridgeDeliveryStatus.FAILED,
        available_at=timezone.now(),
        locked_at=None,
        updated_at=timezone.now(),
    )


def _text_file_share(event):
    """Identify non-audio file shares, including the message inside an edit."""
    from .voice import is_audio_share
    if not isinstance(event, dict):
        return False
    message = event.get("message") if event.get("subtype") == "message_changed" else event
    return (isinstance(message, dict) and message.get("subtype") == "file_share"
            and not is_audio_share(message))


def has_file_caption(event):
    """Select the versioned history identity only for eligible caption creates."""
    return (event.get("subtype") == "file_share" and _text_file_share(event)
            and _file_caption({}, event) is not None)


def blank_file_caption(message):
    """An explicit removal is distinct from an incomplete file observation."""
    return (message.get("subtype") == "file_share" and _text_file_share(message)
            and isinstance(message.get("text"), str) and not message["text"].strip())


def _file_caption_target(channel, event):
    """Only edit an existing caption by this author under the mapping lock."""
    source = dict(channel=channel, source_platform="slack", source_channel_id=channel.slack_channel_id,
                  source_message_id=event["source_message_id"])
    deliveries = CommunityBridgeDelivery.objects.filter(
        **source, target_platform="buzz", target_channel_id=channel.destination_channel_id)
    if deliveries.filter(delivery_type="delete").exists():
        return False
    link = CommunityBridgeMessageLink.objects.filter(
        **source, destination_platform="buzz", destination_channel_id=channel.destination_channel_id).first()
    if link is not None:
        if link.source_deleted_at or link.destination_deleted_at:
            return False
        original = link.source_payload
    else:
        original = deliveries.filter(delivery_type="create").exclude(
            status=CommunityBridgeDeliveryStatus.DEAD).values_list("payload", flat=True).first()
    return bool(original and original.get("source_author_id") == event["source_author_id"]
                and (original.get("metadata") or {}).get("slack_file_caption") is True)


def _file_caption(payload, event):
    """Admit only the author's caption. Never forward file links, blocks or previews."""
    from .voice import file_ids
    message = event.get("message") if event.get("subtype") == "message_changed" else event
    ids = file_ids(message)
    flags = ("is_ext_shared_channel", "is_ext_shared", "is_ext_ws_shared", "is_external_shared",
             "is_shared", "is_org_shared", "is_pending_ext_shared", "pending_shared",
             "is_private", "is_im", "is_mpim", "is_group")
    if (event.get("channel_type") != "channel" or message.get("hidden")
            or any(raw.get(key) for raw in (payload, event, message) for key in flags)
            or message.get("channel_type", "channel") != "channel"
            or message.get("channel", event.get("channel")) != event.get("channel")
            or not _SLACK_RECEIPT_TS.fullmatch(str(message.get("ts") or ""))
            or not isinstance(message.get("text"), str)
            or not ids):
        return None
    # File IDs stay internal for echo suppression. A file object, title, private
    # media URL or attachment is never needed to render or open a thread.
    fields = ("user", "ts", "text", "channel", "thread_ts", "reply_broadcast", "client_msg_id")
    caption = {key: message[key] for key in fields if key in message}
    if not caption["text"].strip():
        # A removal may replace a mirrored caption without deleting the
        # thread. Never create a placeholder for an uncaptioned file.
        if event.get("subtype") != "message_changed" or not _source_revision(payload):
            return None
        caption["text"] = "File caption removed."
    caption["files"] = [{"id": value} for value in ids]
    return caption


def _normalize_slack_event(payload: dict) -> Optional[dict]:
    event = dict(payload.get("event") or {})
    event_type = str(event.get("type") or "").strip()
    if event_type in {"reaction_added", "reaction_removed"}:
        return _normalize_slack_reaction(event, event_type=event_type)
    if event_type != "message":
        return None
    subtype = str(event.get("subtype") or "").strip()
    channel_type = str(event.get("channel_type") or "").strip()
    if channel_type not in BRIDGEABLE_SLACK_CHANNEL_TYPES and not (
        subtype == "message_deleted" and not channel_type
    ):
        return None
    if bool(event.get("is_ext_shared_channel")) or bool(event.get("is_shared")):
        return None

    if bool(event.get("hidden")) and subtype not in {"message_changed", "message_deleted"}:
        return None
    bridge_bot_user_id = str(getattr(settings, "SLACK_BRIDGE_BOT_USER_ID", "") or "").strip()
    workspace_id = str(payload.get("team_id") or "")
    channel_id = str(event.get("channel") or "")

    from .voice import file_ids, is_audio_share

    file_caption = _text_file_share(event)
    if file_caption:
        caption = _file_caption(payload, event)
        if caption is None:
            return None
        if subtype == "message_changed":
            event["message"] = caption
        else:
            event = caption
            subtype = ""

    if subtype in {"", "bot_message", "thread_broadcast"} or (
        subtype == "file_share" and is_audio_share(event)
    ):
        source_message_id = str(event.get("ts") or "").strip()
        user_id = str(event.get("user") or "").strip()
        if not source_message_id or not user_id or user_id == bridge_bot_user_id:
            return None
        source_parent_message_id = _normalize_parent_message_id(
            thread_ts=str(event.get("thread_ts") or "").strip(),
            source_message_id=source_message_id,
        )
        raw_text = str(event.get("text") or "")
        return {
            "delivery_type": CommunityBridgeDeliveryType.CREATE,
            "source_channel_id": str(event.get("channel") or "").strip(),
            "source_message_id": source_message_id,
            "source_parent_message_id": source_parent_message_id,
            "source_author_id": user_id,
            "source_author_display_name": "",
            "text": sanitize_slack_message(event, workspace_id=workspace_id, channel_id=channel_id),
            "attachments": normalize_slack_files(event.get("files") or [])
            + normalize_slack_thread_references(event.get("attachments") or []),
            "metadata": {
                "broadcast": subtype == "thread_broadcast"
                or bool(event.get("reply_broadcast")),
                "slack_created_at": _slack_timestamp_seconds(source_message_id),
                "slack_client_msg_id": str(event.get("client_msg_id") or ""),
                "slack_file_ids": file_ids(event),
                **({"slack_file_caption": True} if file_caption else {}),
                "slack_raw_text": raw_text,
                "slack_display_markdown": sanitize_slack_message(
                    event,
                    workspace_id=workspace_id,
                    channel_id=channel_id,
                    preserve_entities=True,
                ),
            },
        }

    if subtype == "message_changed":
        message = dict(event.get("message") or {})
        source_message_id = str(message.get("ts") or "").strip()
        user_id = str(message.get("user") or "").strip()
        if not source_message_id or not user_id or user_id == bridge_bot_user_id:
            return None
        source_parent_message_id = _normalize_parent_message_id(
            thread_ts=str(message.get("thread_ts") or "").strip(),
            source_message_id=source_message_id,
        )
        raw_text = str(message.get("text") or "")
        return {
            "delivery_type": CommunityBridgeDeliveryType.EDIT,
            "source_channel_id": str(event.get("channel") or "").strip(),
            "source_message_id": source_message_id,
            "source_parent_message_id": source_parent_message_id,
            "source_author_id": user_id,
            "source_author_display_name": "",
            "text": sanitize_slack_message(message, workspace_id=workspace_id, channel_id=channel_id),
            "attachments": normalize_slack_files(message.get("files") or [])
            + normalize_slack_thread_references(message.get("attachments") or []),
            "metadata": {
                "broadcast": str(message.get("subtype") or "").strip()
                == "thread_broadcast"
                or bool(message.get("reply_broadcast")),
                "slack_created_at": _slack_timestamp_seconds(source_message_id),
                "slack_client_msg_id": str(message.get("client_msg_id") or ""),
                "slack_raw_text": raw_text,
                "slack_display_markdown": sanitize_slack_message(
                    message,
                    workspace_id=workspace_id,
                    channel_id=channel_id,
                    preserve_entities=True,
                ),
            },
        }

    if subtype == "message_deleted":
        previous = event.get("previous_message")
        previous = previous if isinstance(previous, dict) else {}
        source_message_id = str(event.get("deleted_ts") or previous.get("ts") or "").strip()
        user_id = str(previous.get("user") or "").strip()
        if not source_message_id or (user_id and user_id == bridge_bot_user_id):
            return None
        if not user_id or not channel_type:
            from .member_channel_events import _external, _private_hint

            # Slack's documented delete envelope can omit the original message
            # and the channel type. Bind that event to the exact public mapping
            # at intake. It carries no actor authority.
            if (
                channel_type not in {"", "channel"}
                or not _SLACK_RECEIPT_TS.fullmatch(source_message_id)
                or not (_SLACK_RECEIPT_ID.fullmatch(workspace_id) and workspace_id.startswith("T"))
                or not (_SLACK_RECEIPT_ID.fullmatch(channel_id) and channel_id.startswith("C"))
                or _external(payload, event)
                or _private_hint(event)
            ):
                return None
        source_parent_message_id = _normalize_parent_message_id(
            thread_ts=str(previous.get("thread_ts") or "").strip(),
            source_message_id=source_message_id,
        )
        return {
            "delivery_type": CommunityBridgeDeliveryType.DELETE,
            "source_channel_id": str(event.get("channel") or "").strip(),
            "source_message_id": source_message_id,
            "source_parent_message_id": source_parent_message_id,
            "source_author_id": user_id,
            "source_author_display_name": "",
            "text": "",
            "attachments": [],
        }

    return None


def _normalize_slack_reaction(event: dict, *, event_type: str) -> Optional[dict]:
    item = dict(event.get("item") or {})
    channel_id = str(item.get("channel") or "").strip()
    target_message_id = str(item.get("ts") or "").strip()
    author_id = str(event.get("user") or "").strip()
    slack_reaction = str(event.get("reaction") or "").strip().lower()
    bridge_bot_user_id = str(
        getattr(settings, "SLACK_BRIDGE_BOT_USER_ID", "") or ""
    ).strip()
    emoji = slack_reaction_to_emoji(slack_reaction)
    if (
        str(item.get("type") or "").strip() != "message"
        or not channel_id
        or not target_message_id
        or not author_id
        or author_id == bridge_bot_user_id
        or not emoji
    ):
        return None
    return {
        "delivery_type": (
            CommunityBridgeDeliveryType.REACTION_ADD
            if event_type == "reaction_added"
            else CommunityBridgeDeliveryType.REACTION_REMOVE
        ),
        "source_channel_id": channel_id,
        "source_message_id": reaction_object_id(
            message_id=target_message_id,
            reaction=slack_reaction,
            author_id=author_id,
        ),
        "source_parent_message_id": target_message_id,
        "source_author_id": author_id,
        "source_author_display_name": "",
        "text": emoji,
        "attachments": [],
        "metadata": {
            "slack_message_id": target_message_id,
            "slack_reaction": slack_reaction,
        },
    }


def _public_source_already_created(channel, event):
    """Deduplicate callbacks and history by source identity, under the mapping lock.

    Delivery status is deliberately irrelevant: retries must reuse the original
    frozen envelope, and a deleted source must never be resurrected by history.
    Explicit operator repair commands enqueue their replacements separately.
    """
    source = dict(
        channel=channel, source_platform=CommunityBridgePlatform.SLACK,
        source_channel_id=channel.slack_channel_id,
        source_message_id=event["source_message_id"],
    )
    deliveries = CommunityBridgeDelivery.objects.filter(
        **source, target_platform=CommunityBridgePlatform.BUZZ,
        target_channel_id=channel.destination_channel_id,
    )
    links = CommunityBridgeMessageLink.objects.filter(
        **source, destination_platform=CommunityBridgePlatform.BUZZ,
        destination_channel_id=channel.destination_channel_id,
    )
    # Slack can promote a previously delivered reply into the channel. Preserve
    # that explicit broadcast representation, but allow it only once as well.
    if event.get("source_parent_message_id") and (event.get("metadata") or {}).get("broadcast"):
        if (deliveries.filter(delivery_type=CommunityBridgeDeliveryType.DELETE).exists()
                or links.filter(Q(source_deleted_at__isnull=False) | Q(destination_deleted_at__isnull=False)).exists()):
            return True
        deliveries = deliveries.filter(payload__metadata__broadcast=True)
        links = links.filter(source_payload__metadata__broadcast=True)
    return (deliveries.filter(delivery_type__in=[CommunityBridgeDeliveryType.CREATE,
                CommunityBridgeDeliveryType.DELETE]).exists() or links.exists())


def _get_enabled_channel(*, source_platform: str, channel_id: str) -> Optional[CommunityBridgeChannel]:
    normalized_channel_id = str(channel_id or "").strip()
    if not normalized_channel_id:
        return None
    filters = {"enabled": True}
    if source_platform == CommunityBridgePlatform.SLACK:
        filters["slack_channel_id"] = normalized_channel_id
    else:
        filters["destination_platform"] = source_platform
        filters["destination_channel_id"] = normalized_channel_id
    # Both live callbacks and public history enter the same transaction fence.
    # A receipt ID alone cannot deduplicate their different IDs for one source.
    return CommunityBridgeChannel.objects.select_for_update().filter(**filters).first()


def _target_platform(*, channel: CommunityBridgeChannel, source_platform: str) -> str:
    if source_platform == CommunityBridgePlatform.SLACK:
        return channel.destination_platform
    if source_platform == channel.destination_platform:
        return CommunityBridgePlatform.SLACK
    raise ValueError("source platform does not match the mapped destination")


def _channel_id_for_platform(*, channel: CommunityBridgeChannel, platform: str) -> str:
    if platform == CommunityBridgePlatform.SLACK:
        return channel.slack_channel_id
    if platform == channel.destination_platform:
        return channel.destination_channel_id
    return ""


def _canonicalize_event(
    *,
    receipt_key: str,
    source_platform: str,
    source_channel_id: str,
    normalized_event: dict,
) -> dict:
    from .member_delivery import clean_metadata
    delivery_type = str(normalized_event.get("delivery_type") or "")
    if delivery_type in {
        CommunityBridgeDeliveryType.REACTION_ADD,
        CommunityBridgeDeliveryType.REACTION_REMOVE,
    } and not emoji_to_slack_reaction(str(normalized_event.get("text") or "")):
        raise ValueError("reaction is not in the approved bridge set")
    attachments = tuple(
        BridgeAttachment(
            title=str(item.get("title") or item.get("url") or "Attachment"),
            url=str(item.get("url") or ""),
        )
        for item in (normalized_event.get("attachments") or [])
        if isinstance(item, dict)
    )
    event = CanonicalBridgeEvent(
        receipt_key=receipt_key,
        source_platform=source_platform,
        source_channel_id=source_channel_id,
        source_message_id=str(normalized_event.get("source_message_id") or ""),
        source_parent_message_id=str(normalized_event.get("source_parent_message_id") or ""),
        source_author_id=str(normalized_event.get("source_author_id") or ""),
        source_author_display_name=str(normalized_event.get("source_author_display_name") or ""),
        delivery_type=delivery_type,
        text=str(normalized_event.get("text") or ""),
        attachments=attachments,
        metadata=clean_metadata(normalized_event.get("metadata")),
    )
    return event.normalized_payload()


def _mark_receipt_ignored(receipt: CommunityBridgeReceipt, *, reason: str, detail: str = "") -> dict:
    receipt.status = CommunityBridgeReceiptStatus.IGNORED
    receipt.error_text = f"{reason}:{detail}" if detail else str(reason or "").strip()
    receipt.processed_at = timezone.now()
    receipt.save(update_fields=["status", "error_text", "processed_at", "updated_at"])
    return {"status": "ignored", "receipt_id": receipt.id, "reason": reason}


def _normalize_parent_message_id(*, thread_ts: str, source_message_id: str) -> str:
    normalized_thread_ts = str(thread_ts or "").strip()
    normalized_source_message_id = str(source_message_id or "").strip()
    if normalized_thread_ts and normalized_thread_ts != normalized_source_message_id:
        return normalized_thread_ts
    return ""


def _slack_timestamp_seconds(value: str) -> int:
    try:
        seconds = int(str(value or "").split(".", 1)[0])
    except (TypeError, ValueError):
        return 0
    return max(0, seconds)


def _source_revision(payload: dict) -> str:
    event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    edited = message.get("edited") if isinstance(message.get("edited"), dict) else {}
    revision = str(event.get("event_ts") or edited.get("ts") or event.get("ts") or "")
    return revision if re.fullmatch(r"[0-9]{1,20}\.[0-9]{1,6}", revision) else ""


def _serialize_delivery(delivery: CommunityBridgeDelivery) -> dict:
    return {
        "id": delivery.id,
        "lease_token": str(delivery.lease_token) if delivery.lease_token else None,
        "canonical_envelope": dict(delivery.canonical_envelope or {}),
        "created_at": int(delivery.created_at.timestamp()),
        "channel_id": delivery.channel_id,
        "target_platform": delivery.target_platform,
        "source_platform": delivery.source_platform,
        "delivery_type": delivery.delivery_type,
        "source_event_key": delivery.source_event_key,
        "source_channel_id": delivery.source_channel_id,
        "source_message_id": delivery.source_message_id,
        "source_parent_message_id": delivery.source_parent_message_id,
        "target_channel_id": delivery.target_channel_id,
        "payload": dict(delivery.payload or {}),
        "attempts": int(delivery.attempts or 0),
        "max_attempts": int(delivery.max_attempts or 0),
        "channel": {
            "audience": delivery.channel.audience,
            "slack_workspace_id": delivery.channel.slack_workspace_id,
            "slack_channel_id": delivery.channel.slack_channel_id,
            "destination_platform": delivery.channel.destination_platform,
            "destination_workspace_id": delivery.channel.destination_workspace_id,
            "destination_channel_id": delivery.channel.destination_channel_id,
            "destination_channel_name": delivery.channel.destination_channel_name,
            "discord_channel_id": delivery.channel.discord_channel_id,
            "slack_channel_name": delivery.channel.slack_channel_name,
            "discord_channel_name": delivery.channel.discord_channel_name,
        },
    }
