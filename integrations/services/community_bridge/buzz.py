import hashlib
import hmac
import re
import time
import uuid
from typing import List, Optional
from urllib.parse import urljoin, urlparse

import requests
from django.conf import settings


EVENT_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_ADAPTER_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")


def _adapter_error_detail(response) -> str:
    """Extract only bounded content-free codes; never return adapter body text."""
    try:
        body = response.json()
    except (ValueError, TypeError, AttributeError):
        return ""
    if not isinstance(body, dict):
        return ""
    return "/".join(
        value for field in ("error", "reason")
        if isinstance(value := body.get(field), str) and _ADAPTER_CODE_RE.fullmatch(value)
    )


def _with_detail(message: str, detail: str) -> str:
    return f"{message} [{detail}]" if detail else message


class BuzzBridgeError(RuntimeError):
    """Retryable bridge failure carrying an optional content-free adapter code."""

    permanent = False

    def __init__(self, message: str = "", *, adapter_error: str = ""):
        """Retain the legacy message prefix and structured adapter error code."""
        super().__init__(message)
        self.adapter_error = adapter_error


class BuzzBridgePermanentError(BuzzBridgeError):
    permanent = True


class BuzzAudienceConflict(BuzzBridgeError):
    """Only an exact Members audience update rejected by the relay CAS."""


def _audience_uuid(value, *, optional=False):
    if optional and value is None:
        return None
    try:
        parsed = uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise BuzzBridgeError("Invalid Members audience identifier") from exc
    if parsed.int == 0 or str(parsed) != str(value):
        raise BuzzBridgeError("Invalid Members audience identifier")
    return str(parsed)


def _audience_keys(values):
    if (not isinstance(values, (list, tuple)) or len(values) > 1000
            or any(not isinstance(key, str) or not EVENT_ID_RE.fullmatch(key) for key in values)
            or len(set(values)) != len(values)):
        raise BuzzBridgeError("Invalid Members audience keys")
    return sorted(values)


def validate_member_scope(value):
    """Closed scope schema; this is server authority, never provider metadata."""
    fields={'channel_id','slack_workspace_id','slack_channel_id','audience',
            'expected_generation','expected_audience_hash'}
    if not isinstance(value,dict) or set(value)!=fields or value.get('audience')!='members':
        raise BuzzBridgeError('Invalid Members delivery scope')
    result=dict(value)
    for name in ('channel_id','expected_generation'):
        result[name]=_audience_uuid(value[name])
    if (not isinstance(value['slack_workspace_id'],str) or not re.fullmatch(r'T[A-Z0-9]{1,99}',value['slack_workspace_id'])
            or not isinstance(value['slack_channel_id'],str) or not re.fullmatch(r'C[A-Z0-9]{1,99}',value['slack_channel_id'])
            or not isinstance(value['expected_audience_hash'],str) or not EVENT_ID_RE.fullmatch(value['expected_audience_hash'])):
        raise BuzzBridgeError('Invalid Members delivery scope')
    return result


class BuzzBridgeClient:
    _private_batch_disabled_until = 0.0
    _private_batch_fallback_seconds = 300

    @classmethod
    def is_configured(cls) -> bool:
        return bool(cls._adapter_url() and cls._api_token() and cls._callback_secret())

    @classmethod
    def validate_callback_signature(cls, body: bytes, timestamp: str, signature: str) -> bool:
        secret = cls._callback_secret()
        if not secret or not timestamp or not signature:
            return False
        try:
            timestamp_value = int(str(timestamp).strip())
        except (TypeError, ValueError):
            return False
        max_age = max(1, int(getattr(settings, "BUZZ_BRIDGE_CALLBACK_MAX_AGE_SECONDS", 300)))
        if abs(int(time.time()) - timestamp_value) > max_age:
            return False
        signed_body = str(timestamp_value).encode("ascii") + b"." + body
        computed = "v1=" + hmac.new(
            secret.encode("utf-8"),
            signed_body,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(computed, str(signature).strip())

    @classmethod
    def deliver(
        cls,
        *,
        delivery_id: str,
        created_at: int,
        operation: str,
        channel_id: str,
        text: str,
        target_message_id: str = "",
        parent_message_id: str = "",
        source_workspace_id: str = "",
        source_channel_id: str = "",
        source_message_id: str = "",
        source_author_id: str = "",
        source_author_display_name: str = "",
        source_author_avatar_url: str = "",
        linked_pubkey: str = "",
        linked_profile_id: str = "",
        source_created_at: int = 0,
        broadcast: bool = False,
        mention_pubkeys: list[str] | None = None,
        member_scope: dict | None = None,
        emojis: list[dict] | None = None,
    ) -> dict:
        adapter_url = cls._validated_adapter_url()
        api_token = cls._api_token()
        if not api_token:
            raise BuzzBridgePermanentError("BUZZ_BRIDGE_ADAPTER_TOKEN is not configured")
        payload = {
            "delivery_id": str(delivery_id),
            "created_at": int(created_at),
            "operation": str(operation),
            "channel_id": str(channel_id),
            "text": str(text or ""),
            "target_message_id": str(target_message_id or "") or None,
            "parent_message_id": str(parent_message_id or "") or None,
            "source_workspace_id": str(source_workspace_id or ""),
            "source_channel_id": str(source_channel_id or ""),
            "source_message_id": str(source_message_id or ""),
            "source_author_id": str(source_author_id or ""),
            "source_author_display_name": str(source_author_display_name or "") or None,
            "source_author_avatar_url": str(source_author_avatar_url or "") or None,
            "linked_pubkey": str(linked_pubkey or "") or None,
            "linked_profile_id": str(linked_profile_id or "") or None,
            "source_created_at": int(source_created_at or 0) or None,
            "broadcast": bool(broadcast),
        }
        if member_scope is not None:
            payload['member_scope'] = validate_member_scope(member_scope)
            if (payload['member_scope']['channel_id'] != payload['channel_id']
                    or payload['member_scope']['slack_workspace_id'] != payload['source_workspace_id']
                    or payload['member_scope']['slack_channel_id'] != payload['source_channel_id']):
                raise BuzzBridgeError('Members delivery scope does not match source')
        if emojis:
            payload['emojis'] = emojis
        if mention_pubkeys:
            payload['mention_pubkeys'] = cls._mention_keys(mention_pubkeys)
        timeout = max(1, min(int(getattr(settings, "BUZZ_BRIDGE_ADAPTER_TIMEOUT_SECONDS", 15)), 60))
        try:
            response = requests.post(
                urljoin(adapter_url, "v1/deliveries"),
                headers={
                    "Authorization": f"Bearer {api_token}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise BuzzBridgeError(f"MLAI Chat adapter request failed: {exc.__class__.__name__}") from exc
        if 400 <= response.status_code < 500 and response.status_code not in {408, 429}:
            detail = _adapter_error_detail(response)
            raise BuzzBridgePermanentError(
                _with_detail(f"MLAI Chat adapter rejected delivery with HTTP {response.status_code}", detail),
                adapter_error=detail,
            )
        if not response.ok:
            detail = _adapter_error_detail(response)
            raise BuzzBridgeError(
                _with_detail(f"MLAI Chat adapter returned HTTP {response.status_code}", detail),
                adapter_error=detail,
            )
        try:
            result = response.json()
        except ValueError as exc:
            raise BuzzBridgeError("MLAI Chat adapter returned invalid JSON") from exc
        destination_channel_id = str(result.get("channel_id") or "").strip()
        message_id = str(result.get("message_id") or "").strip().lower()
        if destination_channel_id != str(channel_id).strip():
            raise BuzzBridgeError("MLAI Chat adapter returned the wrong channel")
        if not EVENT_ID_RE.fullmatch(message_id):
            raise BuzzBridgeError("MLAI Chat adapter returned an invalid event ID")
        return {
            "channel_id": destination_channel_id,
            "message_id": message_id,
            "parent_message_id": str(result.get("parent_message_id") or "").strip(),
        }

    @classmethod
    def private_delivery_receipts(cls, channel_id: str, delivery_ids: list[str]) -> dict:
        """Recover bridge receipts without reading or copying message bodies."""
        channel = str(uuid.UUID(str(channel_id)))
        result = cls._post_adapter("v1/private-audience", {
            "audience": {"action": "inspect", "channel_id": channel,
                         "delivery_ids": delivery_ids},
            "callback_author_pubkeys": [],
        })
        receipts = result.get("deliveries")
        if result.get("channel_id") != channel or not isinstance(receipts, dict):
            raise BuzzBridgeError("Invalid private delivery receipts")
        for key, receipt in receipts.items():
            if key not in delivery_ids or not isinstance(receipt, dict) or not EVENT_ID_RE.fullmatch(str(receipt.get("message_id") or "")):
                raise BuzzBridgeError("Invalid private delivery receipt")
            parent = str(receipt.get("parent_message_id") or "")
            if parent and not EVENT_ID_RE.fullmatch(parent):
                raise BuzzBridgeError("Invalid private parent receipt")
        return receipts

    @classmethod
    def provision_private_conversation(
        cls,
        participant_pubkeys: list[str],
        *,
        callback_author_pubkeys: list[str],
        conversation_name: str = "",
        private_audience: dict | None = None,
    ) -> dict:
        """Idempotently provision an exact-participant private MLAI DM."""
        pubkeys = sorted({str(value or "").strip().lower() for value in participant_pubkeys})
        if len(pubkeys) < 2 or len(pubkeys) > 9 or any(not EVENT_ID_RE.fullmatch(value) for value in pubkeys):
            raise BuzzBridgePermanentError("Private conversations require 2-9 valid public keys")
        callback_pubkeys = sorted(
            {
                str(value or "").strip().lower()
                for value in callback_author_pubkeys
            }
        )
        if (
            not callback_pubkeys
            or len(callback_pubkeys) > 8
            or any(value not in pubkeys for value in callback_pubkeys)
        ):
            raise BuzzBridgePermanentError(
                "Private callback authors must be participant public keys"
            )
        name = str(conversation_name or "").strip()
        if len(name) > 255 or any(character.isprintable() is False for character in name):
            raise BuzzBridgePermanentError("Private conversation name is invalid")
        if private_audience is not None:
            channel = str(uuid.UUID(private_audience["channel_id"]))
            generation = str(uuid.UUID(private_audience["generation"]))
            current = cls._post_adapter("v1/private-audience", {
                "audience": {"action": "inspect", "channel_id": channel},
                "callback_author_pubkeys": [],
            })
            if current.get("channel_id") != channel:
                raise BuzzBridgeError("MLAI Chat adapter returned the wrong private audience")
            result = cls._post_adapter("v1/private-audience", {
                "audience": {"action": "update", "channel_id": channel,
                             "previous_pubkeys": current.get("participant_pubkeys"),
                             "participant_pubkeys": pubkeys,
                             "expected_generation": current.get("generation"),
                             "generation": generation},
                "callback_author_pubkeys": callback_pubkeys,
            })
            if result.get("channel_id") != channel or result.get("generation") != generation:
                raise BuzzBridgeError("MLAI Chat adapter returned the wrong audience generation")
            return {"channel_id": channel, "participant_pubkeys": pubkeys,
                    "callback_author_pubkeys": callback_pubkeys}
        result = cls._post_adapter(
            "v1/private-conversations",
            {
                "participant_pubkeys": pubkeys,
                "callback_author_pubkeys": callback_pubkeys,
                "conversation_name": name or None,
            },
        )
        channel_id = str(result.get("channel_id") or "").strip()
        try:
            uuid.UUID(channel_id)
        except (ValueError, TypeError) as exc:
            raise BuzzBridgeError("MLAI Chat adapter returned an invalid private channel") from exc
        returned = sorted(str(value or "").strip().lower() for value in result.get("participant_pubkeys") or [])
        if returned != pubkeys:
            raise BuzzBridgeError("MLAI Chat adapter returned the wrong private participants")
        returned_callback_pubkeys = sorted(
            str(value or "").strip().lower()
            for value in result.get("callback_author_pubkeys") or []
        )
        if returned_callback_pubkeys != callback_pubkeys:
            raise BuzzBridgeError(
                "MLAI Chat adapter returned the wrong private callback authors"
            )
        return {
            "channel_id": channel_id,
            "participant_pubkeys": returned,
            "callback_author_pubkeys": returned_callback_pubkeys,
        }

    @classmethod
    def upsert_public_channel(
        cls,
        *,
        slack_workspace_id: str,
        slack_channel_id: str,
        audience: str,
        name: str,
        archived: bool,
        about: str | None = None,
        topic: str | None = None,
        channel_id: str = "",
    ) -> dict:
        """Create or update a room mirroring one public Slack channel.

        Audience and registered Slack identity are immutable. The adapter
        derives the room from the Slack IDs unless ``channel_id`` names an
        explicitly adopted Community room. ``about`` and
        ``topic`` of ``None`` leave those room fields unmanaged. A name already
        used by another room raises a permanent error with code
        ``name_conflict``.
        """
        if audience not in {"community", "members"}:
            raise BuzzBridgePermanentError("Public channel room requires an explicit valid audience")
        payload = {
            "slack_workspace_id": str(slack_workspace_id or "").strip(),
            "slack_channel_id": str(slack_channel_id or "").strip(),
            "audience": audience,
            "name": str(name or "").strip(),
            "archived": bool(archived),
        }
        if channel_id:
            payload["channel_id"] = str(uuid.UUID(str(channel_id)))
        if about is not None:
            payload["about"] = about
        if topic is not None:
            payload["topic"] = topic
        result = cls._post_adapter("v1/public-channels", payload)
        returned = str(result.get("channel_id") or "").strip()
        try:
            returned = str(uuid.UUID(returned))
        except (ValueError, TypeError) as exc:
            raise BuzzBridgeError("MLAI Chat adapter returned an invalid public channel") from exc
        if channel_id and returned != payload["channel_id"]:
            raise BuzzBridgeError("MLAI Chat adapter returned the wrong public channel")
        return {
            "channel_id": returned,
            "created": bool(result.get("created")),
            "changed": [str(value) for value in result.get("changed") or []],
        }

    @classmethod
    def notify_read_state(cls, public_keys: list[str], *, revision: int) -> None:
        """Notify verified devices to fetch their authoritative read snapshot."""
        keys = sorted(set(public_keys))
        if not 1 <= len(keys) <= 8 or any(not EVENT_ID_RE.fullmatch(key) for key in keys):
            raise BuzzBridgePermanentError("Read notifications require 1-8 valid public keys")
        result = cls._post_adapter("v1/read-state-notifications", {
            "public_keys": keys, "revision": revision,
        })
        if result.get("accepted") is not True:
            raise BuzzBridgeError("MLAI Chat adapter did not accept the read notification")

    @classmethod
    def inspect_member_audience(cls, channel_id, *, generation):
        """Inspect exact registered Members authority; no implicit update/rebase."""
        channel = _audience_uuid(channel_id)
        result = cls._post_adapter(f"v1/public-channels/{channel}/audience", {
            "action": "inspect", "channel_id": channel, "previous_pubkeys": [],
            "participant_pubkeys": [], "expected_generation": None,
            "generation": _audience_uuid(generation),
        })
        if not isinstance(result, dict) or set(result) != {"channel_id", "generation", "participant_pubkeys"}:
            raise BuzzBridgeError("Invalid Members audience inspection")
        if _audience_uuid(result["channel_id"]) != channel:
            raise BuzzBridgeError("Members audience channel mismatch")
        current = _audience_uuid(result["generation"], optional=True)
        keys = _audience_keys(result["participant_pubkeys"])
        if current is None and keys:
            raise BuzzBridgeError("Unfenced Members audience inspection")
        return {"channel_id": channel, "generation": current, "participant_pubkeys": keys}

    @classmethod
    def update_member_audience(cls, channel_id, *, previous_pubkeys, participant_pubkeys,
                               expected_generation, generation):
        """Send one fixed CAS command; caller durably prepares its UUID first."""
        channel = _audience_uuid(channel_id)
        command = _audience_uuid(generation)
        result = cls._post_adapter(f"v1/public-channels/{channel}/audience", {
            "action": "update", "channel_id": channel,
            "previous_pubkeys": _audience_keys(previous_pubkeys),
            "participant_pubkeys": _audience_keys(participant_pubkeys),
            "expected_generation": _audience_uuid(expected_generation, optional=True),
            "generation": command,
        })
        if (not isinstance(result, dict) or set(result) != {"channel_id", "generation"}
                or _audience_uuid(result["channel_id"]) != channel
                or _audience_uuid(result["generation"]) != command):
            raise BuzzBridgeError("Members audience acknowledgement mismatch")
        return {"channel_id": channel, "generation": command}

    @classmethod
    def inbox_export_frontier(cls, *, community_id, account_key, channel_id, consented_at):
        """Recover a signed, scope-checked pre-consent permanent give-up frontier."""
        payload = {'account_key': account_key, 'channel_id': str(uuid.UUID(str(channel_id))),
                   'consented_at': consented_at.isoformat().replace('+00:00', 'Z')}
        result = cls._post_adapter('v1/inbox-export-frontier', payload)
        from django.utils.dateparse import parse_datetime
        echoed = result.get('request') or {}
        if (result.get('community_id') != community_id or not isinstance(echoed, dict)
                or set(echoed) != set(payload)
                or echoed.get('channel_id') != payload['channel_id']
                or echoed.get('account_key') != account_key
                or not isinstance(echoed.get('consented_at'), str)
                or parse_datetime(echoed['consented_at']) != consented_at):
            raise BuzzBridgeError('Invalid inbox consent recovery scope')
        revision = result.get('applied_revision')
        if not isinstance(revision, str) or not re.fullmatch(r'[0-9]+', revision) or int(revision) > 2**63 - 1:
            raise BuzzBridgeError('Invalid inbox consent recovery revision')
        return int(revision)

    @classmethod
    def push_inbox_cursors(cls, cursors):
        """Return individual results; inbox_observations._normalize_result owns compatibility.

        Items can be rejected independently without invalidating accepted peers.
        """
        if not 1 <= len(cursors) <= 200:
            raise BuzzBridgePermanentError('Inbox observations require 1-200 cursors')
        result = cls._post_adapter('v1/inbox-cursors', {'cursors': cursors})
        responses = result.get('cursors')
        if (not isinstance(responses, list) or len(responses) != len(cursors)
                or any(not isinstance(row, dict) for row in responses)):
            raise BuzzBridgeError('Inbox observations returned an invalid result')
        return responses

    @classmethod
    def unregister_private_conversation(cls, channel_id: str) -> None:
        """Idempotently remove one private-channel adapter registration."""

        try:
            normalized_channel_id = str(uuid.UUID(str(channel_id or "").strip()))
        except (ValueError, TypeError, AttributeError) as exc:
            raise BuzzBridgePermanentError(
                "Private conversation channel must be a valid UUID"
            ) from exc
        cls._delete_adapter(
            f"v1/private-conversations/{normalized_channel_id}"
        )

    @classmethod
    def deliver_private(
        cls,
        *,
        delivery_id: str,
        created_at: int,
        operation: str,
        channel_id: str,
        participant_pubkeys: list[str],
        text: str,
        source_workspace_id: str,
        source_channel_id: str,
        source_message_id: str,
        source_author_id: str,
        source_author_display_name: str,
        source_author_avatar_url: str,
        linked_pubkey: str,
        target_message_id: str = "",
        parent_message_id: str = "",
        mention_pubkeys: list[str] | None = None,
        broadcast: bool = False,
        emojis: list[dict] | None = None,
    ) -> dict:
        result = cls._post_adapter(
            "v1/private-deliveries",
            {
                "delivery_id": str(delivery_id),
                "created_at": int(created_at),
                "operation": str(operation),
                "channel_id": str(channel_id),
                "participant_pubkeys": sorted(participant_pubkeys),
                "text": str(text or ""),
                "source_workspace_id": str(source_workspace_id),
                "source_channel_id": str(source_channel_id),
                "source_message_id": str(source_message_id),
                "source_author_id": str(source_author_id),
                "source_author_display_name": str(source_author_display_name or "") or None,
                "source_author_avatar_url": str(source_author_avatar_url or "") or None,
                "linked_pubkey": str(linked_pubkey),
                "target_message_id": str(target_message_id or "") or None,
                "parent_message_id": str(parent_message_id or "") or None,
                **({'mention_pubkeys': cls._mention_keys(mention_pubkeys)} if mention_pubkeys else {}),
                **({'broadcast': True} if broadcast else {}),
                **({'emojis': emojis} if emojis else {}),
            },
        )
        return cls._validated_private_delivery_result(
            result,
            channel_id=str(channel_id),
        )

    @staticmethod
    def _mention_keys(values):
        if len(values) > 200 or any(not isinstance(value, str) or not EVENT_ID_RE.fullmatch(value) for value in values):
            raise BuzzBridgePermanentError('Mention keys must be at most 200 lowercase public keys')
        return sorted(set(values))

    @classmethod
    def _validated_private_delivery_result(
        cls,
        result: dict,
        *,
        channel_id: str,
    ) -> dict:
        returned_channel = str(result.get("channel_id") or "").strip()
        message_id = str(result.get("message_id") or "").strip().lower()
        returned_parent_message_id = str(result.get("parent_message_id") or "").strip().lower()
        if returned_channel != channel_id or not EVENT_ID_RE.fullmatch(message_id):
            raise BuzzBridgeError("MLAI Chat adapter returned an invalid private delivery")
        if returned_parent_message_id and not EVENT_ID_RE.fullmatch(returned_parent_message_id):
            raise BuzzBridgeError("MLAI Chat adapter returned an invalid private parent message")
        return {
            "channel_id": returned_channel,
            "message_id": message_id,
            "parent_message_id": returned_parent_message_id,
        }

    @classmethod
    def deliver_private_batch(cls, deliveries: list[dict]) -> list[dict]:
        """Deliver an ordered, single-conversation private batch."""

        if not 1 <= len(deliveries) <= 20:
            raise BuzzBridgePermanentError(
                "Private delivery batches require 1-20 deliveries"
            )
        channel_ids = {
            str(delivery.get("channel_id") or "").strip()
            for delivery in deliveries
        }
        if len(channel_ids) != 1:
            raise BuzzBridgePermanentError(
                "Private delivery batches must target one channel"
            )
        if time.monotonic() < cls._private_batch_disabled_until:
            return cls._deliver_private_one_at_a_time(deliveries)
        try:
            result = cls._post_adapter(
                "v1/private-deliveries/batch",
                {"deliveries": deliveries},
            )
        except BuzzBridgePermanentError as exc:
            if "HTTP 404" not in str(exc) and "HTTP 405" not in str(exc):
                raise
            # Rolling deploy compatibility: an older adapter can safely accept
            # the same deterministic deliveries one at a time until its batch
            # route is available.
            cls._private_batch_disabled_until = (
                time.monotonic() + cls._private_batch_fallback_seconds
            )
            return cls._deliver_private_one_at_a_time(deliveries)
        except BuzzBridgeError:
            # A relay batch can cross an upstream timeout after storing only a
            # prefix of its events. Every event is deterministic, and the
            # adapter treats an already-stored event as a successful retry, so
            # degrading to individual requests is both safe and substantially
            # faster than retrying the same failing batch forever.
            cls._private_batch_disabled_until = (
                time.monotonic() + cls._private_batch_fallback_seconds
            )
            return cls._deliver_private_one_at_a_time(deliveries)
        raw_results = result.get("deliveries")
        if not isinstance(raw_results, list) or len(raw_results) != len(deliveries):
            raise BuzzBridgeError("MLAI Chat adapter returned an invalid private batch")
        validated = []
        for delivery, raw_result in zip(deliveries, raw_results):
            if not isinstance(raw_result, dict):
                raise BuzzBridgeError(
                    "MLAI Chat adapter returned an invalid private batch"
                )
            returned_channel = str(raw_result.get("channel_id") or "").strip()
            message_id = str(raw_result.get("message_id") or "").strip().lower()
            parent_message_id = str(
                raw_result.get("parent_message_id") or ""
            ).strip().lower()
            if (
                returned_channel != str(delivery.get("channel_id") or "")
                or not EVENT_ID_RE.fullmatch(message_id)
                or (
                    parent_message_id
                    and not EVENT_ID_RE.fullmatch(parent_message_id)
                )
            ):
                raise BuzzBridgeError(
                    "MLAI Chat adapter returned an invalid private batch delivery"
                )
            validated.append(
                {
                    "channel_id": returned_channel,
                    "message_id": message_id,
                    "parent_message_id": parent_message_id,
                }
            )
        return validated

    @classmethod
    def _deliver_private_one_at_a_time(cls, deliveries: list[dict]) -> list[dict]:
        return [
            cls._validated_private_delivery_result(
                cls._post_adapter("v1/private-deliveries", delivery),
                channel_id=str(delivery.get("channel_id") or ""),
            )
            for delivery in deliveries
        ]

    @classmethod
    def read_voice(cls, **reference) -> bytes:
        """Read one attachment through the authenticated, event-scoped adapter."""
        return cls._read_attachment("v1/voice-media", "audio/wav", "voice", reference)

    @classmethod
    def read_image(cls, **reference) -> bytes:
        """Read one signed image through the same event-scoped adapter export."""
        return cls._read_attachment("v1/image-media", reference["mime"], "image", reference)

    @classmethod
    def read_file(cls, **reference) -> bytes:
        """Read one signed video, document or other file through the adapter export."""
        return cls._read_attachment("v1/file-media", reference["mime"], "file", reference)

    @classmethod
    def _read_attachment(cls, path: str, content_type: str, label: str, reference: dict) -> bytes:
        api_token = cls._api_token()
        if not api_token:
            raise BuzzBridgePermanentError("BUZZ_BRIDGE_ADAPTER_TOKEN is not configured")
        size = reference["size"]
        try:
            with requests.post(
                urljoin(cls._validated_adapter_url(), path),
                headers={"Authorization": f"Bearer {api_token}", "Accept": content_type,
                         "Accept-Encoding": "identity"},
                json=reference,
                stream=True,
                allow_redirects=False,
                timeout=(4, 20),
            ) as response:
                if response.status_code in {400, 401, 403}:
                    raise BuzzBridgePermanentError(f"MLAI Chat rejected the linked {label} attachment")
                if response.status_code != 200:
                    raise BuzzBridgeError(f"MLAI Chat {label} attachment unavailable")
                if (response.headers.get("Content-Type") != content_type
                        or response.headers.get("Content-Length") != str(size)):
                    raise BuzzBridgeError(f"MLAI Chat returned invalid {label} attachment metadata")
                content = bytearray()
                for chunk in response.iter_content(chunk_size=65_536):
                    if len(chunk) > size - len(content):
                        raise BuzzBridgeError(f"MLAI Chat returned an oversized {label} attachment")
                    content.extend(chunk)
        except requests.RequestException:
            raise BuzzBridgeError(f"MLAI Chat {label} attachment transfer failed") from None
        return bytes(content)

    @classmethod
    def _post_adapter(cls, path: str, payload: dict) -> dict:
        adapter_url = cls._validated_adapter_url()
        api_token = cls._api_token()
        if not api_token:
            raise BuzzBridgePermanentError("BUZZ_BRIDGE_ADAPTER_TOKEN is not configured")
        timeout = max(1, min(int(getattr(settings, "BUZZ_BRIDGE_ADAPTER_TIMEOUT_SECONDS", 15)), 60))
        try:
            response = requests.post(
                urljoin(adapter_url, path),
                headers={"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"},
                json=payload,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise BuzzBridgeError(f"MLAI Chat adapter request failed: {exc.__class__.__name__}") from exc
        if 400 <= response.status_code < 500 and response.status_code not in {408, 429}:
            detail = _adapter_error_detail(response)
            if (response.status_code == 409 and detail == "audience_conflict"
                    and re.fullmatch(r"v1/public-channels/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/audience", path)
                    and payload.get("action") == "update"):
                raise BuzzAudienceConflict("Members audience changed", adapter_error="audience_conflict")
            raise BuzzBridgePermanentError(
                _with_detail(f"MLAI Chat adapter rejected request with HTTP {response.status_code}", detail),
                adapter_error=detail,
            )
        if not response.ok:
            detail = _adapter_error_detail(response)
            raise BuzzBridgeError(
                _with_detail(f"MLAI Chat adapter returned HTTP {response.status_code}", detail),
                adapter_error=detail,
            )
        try:
            result = response.json()
        except ValueError as exc:
            raise BuzzBridgeError("MLAI Chat adapter returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise BuzzBridgeError("MLAI Chat adapter returned invalid JSON")
        return result

    @classmethod
    def _delete_adapter(cls, path: str) -> None:
        adapter_url = cls._validated_adapter_url()
        api_token = cls._api_token()
        if not api_token:
            raise BuzzBridgePermanentError(
                "BUZZ_BRIDGE_ADAPTER_TOKEN is not configured"
            )
        timeout = max(
            1,
            min(
                int(
                    getattr(
                        settings,
                        "BUZZ_BRIDGE_ADAPTER_TIMEOUT_SECONDS",
                        15,
                    )
                ),
                60,
            ),
        )
        try:
            response = requests.delete(
                urljoin(adapter_url, path),
                headers={"Authorization": f"Bearer {api_token}"},
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise BuzzBridgeError(
                "MLAI Chat adapter unregister request failed: "
                f"{exc.__class__.__name__}"
            ) from exc
        if 400 <= response.status_code < 500 and response.status_code not in {
            408,
            429,
        }:
            detail = _adapter_error_detail(response)
            raise BuzzBridgePermanentError(
                _with_detail(
                    "MLAI Chat adapter rejected unregister request with HTTP "
                    f"{response.status_code}",
                    detail,
                ),
                adapter_error=detail,
            )
        if not response.ok:
            detail = _adapter_error_detail(response)
            raise BuzzBridgeError(
                _with_detail(
                    "MLAI Chat adapter unregister returned HTTP "
                    f"{response.status_code}",
                    detail,
                ),
                adapter_error=detail,
            )

    @classmethod
    def lookup_messages(
        cls,
        *,
        channel_id: str,
        source_workspace_id: str,
        source_channel_id: str,
        source_message_ids: List[str],
        destination_message_ids: Optional[List[str]] = None,
    ) -> list[dict]:
        """Return active trusted bridge events for reconciliation only."""

        requested_sources = {
            str(message_id or "").strip() for message_id in source_message_ids
        }
        requested_destinations = {
            str(message_id or "").strip().lower()
            for message_id in (destination_message_ids or [])
            if str(message_id or "").strip()
        }
        if not requested_sources and not requested_destinations:
            return []
        if len(requested_sources) + len(requested_destinations) > 200:
            raise BuzzBridgePermanentError("MLAI Chat lookup is limited to 200 identifiers")
        adapter_url = cls._validated_adapter_url()
        api_token = cls._api_token()
        if not api_token:
            raise BuzzBridgePermanentError("BUZZ_BRIDGE_ADAPTER_TOKEN is not configured")
        timeout = max(
            1,
            min(
                int(getattr(settings, "BUZZ_BRIDGE_ADAPTER_TIMEOUT_SECONDS", 15)),
                60,
            ),
        )
        try:
            response = requests.post(
                urljoin(adapter_url, "v1/lookups"),
                headers={
                    "Authorization": f"Bearer {api_token}",
                    "Content-Type": "application/json",
                },
                json={
                    "channel_id": str(channel_id),
                    "source_workspace_id": str(source_workspace_id),
                    "source_channel_id": str(source_channel_id),
                    "source_message_ids": sorted(requested_sources),
                    "destination_message_ids": sorted(requested_destinations),
                },
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise BuzzBridgeError(
                f"MLAI Chat adapter lookup failed: {exc.__class__.__name__}"
            ) from exc
        if 400 <= response.status_code < 500 and response.status_code not in {408, 429}:
            detail = _adapter_error_detail(response)
            raise BuzzBridgePermanentError(
                _with_detail(f"MLAI Chat adapter rejected lookup with HTTP {response.status_code}", detail),
                adapter_error=detail,
            )
        if not response.ok:
            detail = _adapter_error_detail(response)
            raise BuzzBridgeError(
                _with_detail(f"MLAI Chat adapter lookup returned HTTP {response.status_code}", detail),
                adapter_error=detail,
            )
        try:
            result = response.json()
        except ValueError as exc:
            raise BuzzBridgeError("MLAI Chat adapter lookup returned invalid JSON") from exc
        if not isinstance(result, dict) or str(result.get("channel_id") or "").strip() != str(channel_id).strip():
            raise BuzzBridgeError("MLAI Chat adapter lookup returned the wrong channel")
        matches = result.get("matches")
        if not isinstance(matches, list) or len(matches) > 500:
            raise BuzzBridgeError("MLAI Chat adapter lookup returned invalid matches")
        validated = []
        for match in matches:
            if not isinstance(match, dict):
                raise BuzzBridgeError("MLAI Chat adapter lookup returned an invalid match")
            source_message_id = str(match.get("source_message_id") or "").strip()
            destination_message_id = str(
                match.get("destination_message_id") or ""
            ).strip().lower()
            parent_message_id = str(match.get("parent_message_id") or "").strip().lower()
            if source_message_id not in requested_sources:
                raise BuzzBridgeError("MLAI Chat adapter lookup returned an unknown source message")
            if not EVENT_ID_RE.fullmatch(destination_message_id):
                raise BuzzBridgeError("MLAI Chat adapter lookup returned an invalid event ID")
            if parent_message_id and not EVENT_ID_RE.fullmatch(parent_message_id):
                raise BuzzBridgeError("MLAI Chat adapter lookup returned an invalid parent ID")
            try:
                created_at = int(match.get("created_at") or 0)
            except (TypeError, ValueError) as exc:
                raise BuzzBridgeError(
                    "MLAI Chat adapter lookup returned an invalid timestamp"
                ) from exc
            if created_at <= 0:
                raise BuzzBridgeError("MLAI Chat adapter lookup returned an invalid timestamp")
            validated.append(
                {
                    "source_message_id": source_message_id,
                    "destination_message_id": destination_message_id,
                    "parent_message_id": parent_message_id,
                    "broadcast": bool(match.get("broadcast")),
                    "created_at": created_at,
                }
            )
        return validated

    @staticmethod
    def _adapter_url() -> str:
        return str(getattr(settings, "BUZZ_BRIDGE_ADAPTER_URL", "") or "").strip()

    @staticmethod
    def _api_token() -> str:
        return str(getattr(settings, "BUZZ_BRIDGE_ADAPTER_TOKEN", "") or "").strip()

    @staticmethod
    def _callback_secret() -> str:
        return str(getattr(settings, "BUZZ_BRIDGE_CALLBACK_SECRET", "") or "").strip()

    @classmethod
    def _validated_adapter_url(cls) -> str:
        value = cls._adapter_url()
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise BuzzBridgePermanentError("BUZZ_BRIDGE_ADAPTER_URL must be an absolute HTTP URL")
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise BuzzBridgePermanentError(
                "BUZZ_BRIDGE_ADAPTER_URL must not contain credentials, a query, or a fragment"
            )
        return value.rstrip("/") + "/"
