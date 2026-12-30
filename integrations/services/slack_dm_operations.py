"""Resumable compose requests in the existing per-connection Slack sync cursor."""

import hashlib
import json
import logging
import re
import time
import uuid
from contextvars import ContextVar

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from rest_framework.exceptions import NotFound, ValidationError

from integrations.models import ExternalServiceConnection, SlackDmMirrorGrant
from integrations.services import slack_dm_mirror as dm
from integrations.services.slack_chat_refresh import _authorized_conversation
from integrations.services.slack_oauth_authority import current_slack_oauth_generation

_PENDING = "dm_compose_pending_v1"
_RESULTS = "dm_compose_results_v1"
_running = ContextVar("dm_compose", default=None)
logger = logging.getLogger(__name__)


def prioritize_user(user_id):
    """Let background Slack reads yield briefly while this owner opens or sends."""
    if getattr(settings, "MESSAGE_SYNC_DM_PRIORITY_ENABLED", False):
        try:
            cache.set(f"dm-interactive:{user_id}", True, 5)
        except Exception:
            logger.debug("Private priority cache unavailable")


def defer_background_read(user_id):
    """Return whether to defer a background page before taking consent locks."""
    if getattr(settings, "MESSAGE_SYNC_DM_PRIORITY_ENABLED", False):
        try:
            return bool(cache.get(f"dm-interactive:{user_id}"))
        except Exception:
            pass
    return False


def _scope(grant, device, ids):
    values = (
        grant.pk, grant.user_id, grant.connection_id, grant.slack_workspace_id,
        grant.slack_user_id, grant.consent_version, dm._grant_consent_generation(grant),
        dm.connection_slack_oauth_generation(grant.connection), device.pk,
        device.public_key, str(device.verified_at), ids,
    )
    return hashlib.sha256(json.dumps(values, default=str).encode()).hexdigest()


def _validate(grant, public_key, ids):
    device = dm._active_verified_device(grant.user_id, public_key)
    scopes = dm.DIRECT_DM_SCOPES if len(ids) == 1 else dm.DIRECT_DM_SCOPES | dm.GROUP_DM_SCOPES
    authority = dm._capture_slack_grant_api_authority(grant, refresh_token=False)
    if (not device or not grant.user.is_active or grant.slack_user_id in ids
            or not dm._slack_grant_api_authority_is_current(
                grant, grant.connection, authority, required_scopes=scopes)
            or authority.oauth_generation != current_slack_oauth_generation(grant.user_id)):
        raise dm.SlackDmMirrorAuthorizationError("Slack or device access has changed.")
    return _scope(grant, device, ids)


def guard_compose(grant, connection):
    """Invalidate a worker that crossed a disconnect, device change or replacement."""
    running = _running.get()
    if running is None:
        return
    key, op = running
    connection = connection or grant.connection
    grant.connection = connection
    device = dm._active_verified_device(grant.user_id, op["device"])
    current = ((connection.sync_cursor or {}).get(_PENDING) or {}).get(key, {})
    if (current.get("id") != op["id"] or current.get("until", 0) <= time.time()
            or not device or _scope(grant, device, op["ids"]) != key):
        raise dm.SlackDmMirrorAuthorizationError("Slack conversation request expired.")


def _ready(grant, device, ids, result):
    room = grant.conversations.filter(
        status="live", mlai_channel_id=result["channel"],
        participant_slack_ids=sorted([grant.slack_user_id, *ids]),
    ).first()
    if not room or not room.participant_hash or device not in dm._conversation_owner_device_pubkeys(room):
        return None
    room.grant = grant
    dm._assert_slack_conversation_writable(room)
    from .slack_roo import ai_recipient_user_ids
    if set(ids).intersection(ai_recipient_user_ids(grant.slack_workspace_id)):
        dm._require_roo_ai_consent(grant.user_id)
    rows = room.deliveries.filter(
        source_platform="buzz", operation="create",
        source_message_id__startswith=dm.REGISTRATION_STATE_PREFIX,
    )
    if rows.filter(status__in=["pending", "processing"]).exists():
        return None
    record = rows.filter(
        status="completed", metadata__registration_state=dm.REGISTRATION_STATE_ACTIVE,
        metadata__channel_id=str(room.mlai_channel_id),
        metadata__consent_generation=dm._grant_consent_generation(grant),
        metadata__participant_hash=room.participant_hash,
    ).order_by("-pk").first()
    if (not record or dm._registration_slack_participant_ids(record) != sorted(room.participant_slack_ids)
            or sorted(record.metadata.get("participant_pubkeys", [])) != sorted(room.participant_buzz_pubkeys)
            or device not in record.metadata.get("callback_author_pubkeys", [])):
        return None
    return {"state": "ready", "request_id": result["id"],
            "slack_conversation_id": room.slack_conversation_id,
            "mlai_channel_id": str(room.mlai_channel_id), "display_name": dm._conversation_name(room)}


def request_compose(grant, public_key, recipients, request_id=None, *, lookup_only=False):
    """Join an existing open or enqueue it without waiting on a busy provider."""
    if not 1 <= len(recipients) <= 8 or not all(isinstance(x, str) and re.fullmatch(r"[A-Z0-9]{1,100}", x.strip()) for x in recipients):
        raise ValidationError("Invalid Slack recipient.")
    ids = sorted({x.strip() for x in recipients})
    device = public_key.strip().lower()
    if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id)):
        raise ValidationError("Invalid conversation request.")
    key = _validate(grant, device, ids)
    now = time.time()
    cursor = grant.connection.sync_cursor or {}
    result = cursor.get(_RESULTS, {}).get(key, {})
    if result.get("until", 0) > now and (not request_id or request_id == result["id"]):
        if result.get("error"):
            if request_id or lookup_only:
                return 409, {"error": result["error"], "detail": result["detail"]}
        else:
            ready = _ready(grant, device, ids, result)
            if ready:
                return 200, ready
    pending = cursor.get(_PENDING, {}).get(key, {})
    if pending.get("until", 0) > now and (not request_id or request_id == pending["id"]):
        return 202, {"state": "provisioning", "request_id": pending["id"]}
    if request_id or lookup_only:
        return 409, {"error": "dm_request_expired", "detail": "This request expired. Reopen the conversation."}
    prioritize_user(grant.user_id)
    with transaction.atomic():
        connection = ExternalServiceConnection.objects.select_for_update(skip_locked=True).filter(
            pk=grant.connection_id, user_id=grant.user_id,
        ).first()
        if connection is None:
            return 202, {"state": "waiting"}
        cursor = dict(connection.sync_cursor or {})
        if cursor.get(_RESULTS, {}).get(key, {}) != result:
            return 202, {"state": "waiting"}
        grant.connection = connection
        if _validate(grant, device, ids) != key:
            raise dm.SlackDmMirrorAuthorizationError("Slack access changed.")
        queue = {k: v for k, v in cursor.get(_PENDING, {}).items() if v["until"] > now}
        if key not in queue:
            if len(queue) >= 8:
                return 429, {"error": "dm_queue_full"}
            queue[key] = {"id": uuid.uuid4().hex, "ids": ids, "device": device,
                          "until": now + 180, "created": now}
            cursor[_PENDING] = queue
            connection.sync_cursor = cursor
            connection.save(update_fields=["sync_cursor"])
        return 202, {"state": "provisioning", "request_id": queue[key]["id"]}


def _claim():
    now = time.time()
    with transaction.atomic():
        # Read IDs only. Locking an entire candidate page would serialize
        # independent workers and user requests behind the first owner.
        eligible = ExternalServiceConnection.objects.filter(provider="slack", sync_cursor__has_key=_PENDING)
        for pk in eligible.order_by("pk").values_list("pk", flat=True)[:32]:
            connection = eligible.select_for_update(skip_locked=True).only("sync_cursor").filter(pk=pk).first()
            if connection is None:
                continue
            cursor = dict(connection.sync_cursor)
            queue = {k: v for k, v in cursor[_PENDING].items() if v["until"] > now}
            if not queue:
                cursor.pop(_PENDING)
                connection.sync_cursor = cursor
                connection.save(update_fields=["sync_cursor"])
                continue
            # Never replay a claimed provider call on an ambiguous worker exit.
            key, op = min(queue.items(), key=lambda item: item[1]["created"])
            if op.get("claimed"):
                continue
            op["claimed"] = True
            cursor[_PENDING] = queue
            connection.sync_cursor = cursor
            connection.save(update_fields=["sync_cursor"])
            return connection.pk, key, op


def process_compose():
    """Run one durable intent. Only the authoritative claim may publish a result."""
    claim = _claim()
    if not claim:
        return False
    connection_id, key, op = claim
    token = _running.set((key, op))
    result = {"id": op["id"], "until": time.time() + 300}
    try:
        grant = SlackDmMirrorGrant.objects.select_related("connection", "user").get(connection_id=connection_id)
        if _validate(grant, op["device"], op["ids"]) != key:
            raise dm.SlackDmMirrorAuthorizationError("Slack access changed.")
        prioritize_user(grant.user_id)
        opened = dm.open_slack_dm(grant, slack_user_ids=op["ids"], authenticated_public_key=op["device"])
        if not opened.get("mlai_channel_id"):
            raise dm.SlackDmMirrorError("This conversation is not ready yet.")
        result["channel"] = opened["mlai_channel_id"]
    except Exception as exc:
        logger.warning("Private compose request_id=%s error=%s", op["id"], type(exc).__name__)
        result.update(error="dm_open_unconfirmed", detail="Couldn’t confirm the conversation. Check your DMs before trying again.")
        if getattr(exc, "code", None) == "roo_group_dm_refused":
            result.update(error="roo_group_dm_refused", detail="Slack would not add Roo. Use a direct message instead.")
        elif isinstance(exc, dm.SlackDmMirrorAuthorizationError):
            result.update(error="slack_authority_changed", detail="Check Slack access and device verification in Settings.")
        elif isinstance(exc, dm.SlackDmMirrorError) and "internal members" in str(exc):
            result.update(error="slack_recipient_ineligible", detail="Choose an internal Slack member or an eligible agent.")
    finally:
        _running.reset(token)
    with transaction.atomic():
        connection = ExternalServiceConnection.objects.select_for_update().filter(pk=connection_id).first()
        if not connection:
            return True
        cursor = dict(connection.sync_cursor or {})
        queue = cursor.get(_PENDING, {})
        if queue.get(key, {}).get("id") != op["id"]:
            return True
        del queue[key]
        if not queue:
            cursor.pop(_PENDING, None)
        recent = {k: v for k, v in cursor.get(_RESULTS, {}).items() if v["until"] > time.time()}
        recent[key] = result
        cursor[_RESULTS] = dict(sorted(recent.items(), key=lambda item: item[1]["until"])[-16:])
        connection.sync_cursor = cursor
        connection.save(update_fields=["sync_cursor"])
    logger.info("Private compose request_id=%s elapsed_ms=%.0f", op["id"], (time.time()-op["created"])*1000)
    return True


def delivery_receipts(user, public_key, channel_id, ids):
    """Only return statuses for this device's own creates in the current audience."""
    if not isinstance(ids, list) or not 1 <= len(ids) <= 20 or not all(
            isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) for value in ids):
        raise ValidationError("Provide one to twenty message IDs.")
    room = _authorized_conversation(user, channel_id, public_key)
    if not room.participant_hash or public_key not in dm._conversation_owner_device_pubkeys(room):
        raise NotFound()
    _validate(room.grant, public_key, [x for x in room.participant_slack_ids if x != room.grant.slack_user_id])
    states = dict.fromkeys(ids, "unconfirmed")
    for event, status, ts in room.deliveries.filter(
        source_platform="buzz", source_author_id=public_key, source_message_id__in=ids,
        operation="create", metadata__participant_hash=room.participant_hash,
    ).values_list("source_message_id", "status", "metadata__slack_ts"):
        if status == "completed" and re.fullmatch(r"[0-9]+\.[0-9]+", str(ts or "")):
            states[event] = "confirmed"
        elif status in {"pending", "processing"}:
            states[event] = "pending"
        elif status in {"failed", "dead"}:
            states[event] = "stopped"
    return {"deliveries": states}
