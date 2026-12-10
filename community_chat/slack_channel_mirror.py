"""Create and archive shared channels from MLAI Chat by asking Slack first.

Slack is the single source for every channel the two apps share. MLAI Chat
never makes a shared room itself: a member's "create channel" becomes a Slack
``conversations.create`` by the MLAI Bridge bot, and the existing Slack to
Chat lifecycle path (``community_bridge.member_channels``) then makes the room
from the derived room id, exactly as for a channel made in Slack. Archiving
works the same way in reverse. Because the room only ever follows Slack, a
change can never echo back and no second room can appear.

Switch: ``COMMUNITY_CHAT_SLACK_CHANNEL_MIRROR_ENABLED`` (default off). The
bridge bot (``SLACK_BRIDGE_BOT_TOKEN``) needs the Slack bot scopes
``channels:manage``, ``channels:write.invites`` and ``channels:join``.
"""

import hashlib
import logging
import re
import unicodedata
import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from integrations import http_client
from integrations.models import (
    CommunityBridgeChannel,
    CommunityBridgeChannelSource,
    CommunityBridgeMirrorDecision,
    CommunityBridgePlatform,
    SlackDmMirrorGrant,
    SlackDmMirrorGrantStatus,
)

from .authentication import CommunityChatAccountAuthentication
from .permissions import account_chat_role, is_chat_admin
from .throttles import CommunityChatScopedThrottle

logger = logging.getLogger(__name__)

REQUIRED_BOT_SCOPES = frozenset({"channels:manage", "channels:write.invites", "channels:join"})
MAX_NAME_CHARS = 80
MAX_PURPOSE_CHARS = 250
_SCOPE_ERRORS = frozenset({"missing_scope", "not_allowed_token_type", "no_permission",
                           "restricted_action", "invalid_auth", "not_authed", "account_inactive",
                           "token_revoked"})


class SlackRefused(Exception):
    """Slack answered ``ok: false``; ``code`` is Slack's own error string."""

    def __init__(self, code):
        super().__init__(code)
        self.code = str(code or "invalid_slack_response")[:60]


def enabled():
    return bool(getattr(settings, "COMMUNITY_CHAT_SLACK_CHANNEL_MIRROR_ENABLED", False))


def workspace_id():
    return str(getattr(settings, "MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID", "") or "").strip()


def derived_room_id(workspace, channel):
    """The MLAI Chat room id the bridge adapter derives for a public Slack channel.

    Mirrors ``buzz_core::bridge_public::room_id`` (UUID v5 layout over SHA-256).
    """
    digest = bytearray(hashlib.sha256(f"mlai:slack-public-room:v1:{workspace}:{channel}".encode()).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x50
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def slack_name(value):
    """Slack's channel-name rules: lowercase letters, digits, - and _, at most 80."""
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9_-]+", "-", text).strip("-_")
    return text[:MAX_NAME_CHARS].rstrip("-_")


def _bot_token():
    token = str(getattr(settings, "SLACK_BRIDGE_BOT_TOKEN", "") or "").strip()
    if not token.startswith("xoxb-"):
        raise SlackRefused("bridge_bot_not_configured")
    return token


def _call(method, token, payload):
    response = http_client.post(
        f"https://slack.com/api/{method}", json=payload,
        headers={"Authorization": f"Bearer {token}"}, timeout=8, allow_redirects=False,
    )
    response.raise_for_status()
    data = response.json()
    if data.get("ok") is not True:
        raise SlackRefused(data.get("error"))
    return data


def creator_grant(user):
    """The member's live Slack link in the bridged workspace, or ``None``."""
    workspace = workspace_id()
    if not workspace:
        return None
    return SlackDmMirrorGrant.objects.filter(
        user=user, slack_workspace_id=workspace, status=SlackDmMirrorGrantStatus.ACTIVE,
        revoked_at__isnull=True,
    ).order_by("-consented_at", "-pk").first()


def _queue_room(row, grant):
    """Ask the existing lifecycle lane to read the channel through the creator."""
    from integrations.services.community_bridge import member_channels

    reason = member_channels.info_reader_hint_reason(grant.pk, timezone.now()) or "channel_created"
    member_channels.queue_refresh(row.slack_workspace_id, row.slack_channel_id, reason=reason)


def create_channel(user, *, name, purpose=""):
    """Create a public Slack channel for ``user`` and reserve its bridge row.

    Returns ``(status, body)`` for the view. The room itself appears when the
    bridge worker processes the queued refresh, usually within seconds.
    """
    grant = creator_grant(user)
    if grant is None:
        return 409, {"error": "slack_not_linked"}
    handle = slack_name(name)
    if not handle:
        return 400, {"error": "invalid_channel_name"}
    purpose = str(purpose or "").strip()[:MAX_PURPOSE_CHARS]
    workspace = grant.slack_workspace_id
    try:
        token = _bot_token()
        created = _call("conversations.create", token, {"name": handle, "is_private": False})
    except SlackRefused as exc:
        if exc.code in {"name_taken", "invalid_name_specials", "invalid_name", "invalid_name_maxlength",
                        "invalid_name_punctuation", "invalid_name_required"}:
            return 409 if exc.code == "name_taken" else 400, {"error": exc.code}
        logger.warning("slack_channel_mirror_create_refused error=%s", exc.code)
        return 503, {"error": "slack_permission_missing" if exc.code in _SCOPE_ERRORS | {
            "bridge_bot_not_configured"} else "slack_unavailable"}
    except http_client.RequestException as exc:
        logger.warning("slack_channel_mirror_create_failed error=%s", type(exc).__name__)
        return 503, {"error": "slack_unavailable"}

    channel = created.get("channel") or {}
    channel_id = str(channel.get("id") or "")
    if not channel_id.startswith("C") or channel.get("is_private") is not False:
        logger.warning("slack_channel_mirror_unverified_create")
        return 503, {"error": "slack_unavailable"}
    actual_name = str(channel.get("name") or handle)

    # Reserve the mapping before the creator joins, so the Slack events the
    # invite causes find a known row and the room is attributed to its creator.
    with transaction.atomic():
        row, _ = CommunityBridgeChannel.objects.select_for_update().get_or_create(
            slack_channel_id=channel_id,
            defaults={
                "slack_workspace_id": workspace,
                "slack_channel_name": actual_name,
                "audience": "members",
                "destination_platform": CommunityBridgePlatform.BUZZ,
                "enabled": False,
                "lifecycle_source": CommunityBridgeChannelSource.EVENT,
                "mirror_decision": CommunityBridgeMirrorDecision.MIRROR,
                "slack_purpose": purpose,
                "room_sync_pending": True,
                "audience_sync_pending": True,
                "room_state": {"requested_from_chat": {"user_id": user.pk, "at": timezone.now().isoformat()}},
            },
        )

    try:
        _call("conversations.invite", token, {"channel": channel_id, "users": grant.slack_user_id})
    except SlackRefused as exc:
        if exc.code != "already_in_channel":
            # Without its creator the room would have nobody in it. Archive the
            # empty Slack channel rather than leave an orphan behind.
            logger.warning("slack_channel_mirror_invite_refused error=%s", exc.code)
            try:
                _call("conversations.archive", token, {"channel": channel_id})
            except (SlackRefused, http_client.RequestException):
                pass
            return 503, {"error": "slack_permission_missing" if exc.code in _SCOPE_ERRORS else "slack_unavailable"}
    except http_client.RequestException as exc:
        logger.warning("slack_channel_mirror_invite_failed error=%s", type(exc).__name__)
        _queue_room(row, grant)
        return 202, _created_body(row)
    if purpose:
        try:
            _call("conversations.setPurpose", token, {"channel": channel_id, "purpose": purpose})
        except (SlackRefused, http_client.RequestException):
            pass  # Text is optional; the channel and room still work.
    _queue_room(row, grant)
    return 201, _created_body(row)


def _created_body(row):
    return {
        "slack_channel_id": row.slack_channel_id,
        "slack_channel_name": row.slack_channel_name,
        "channel_id": row.destination_channel_id or derived_room_id(row.slack_workspace_id, row.slack_channel_id),
        "ready": bool(row.destination_channel_id),
    }


def channel_status(slack_channel_id):
    row = CommunityBridgeChannel.objects.filter(
        slack_channel_id=slack_channel_id, destination_platform=CommunityBridgePlatform.BUZZ,
    ).first()
    if row is None:
        return 404, {"error": "unknown_channel"}
    return 200, {**_created_body(row), "archived": bool(row.slack_archived), "error": row.room_sync_error}


def archive_channel(user, role, room_id):
    """Archive the Slack channel behind a shared room; the room follows Slack."""
    row = CommunityBridgeChannel.objects.filter(
        destination_platform=CommunityBridgePlatform.BUZZ, destination_channel_id=room_id,
    ).first()
    if row is None:
        return 404, {"error": "not_a_slack_channel"}
    requested = (row.room_state or {}).get("requested_from_chat") or {}
    if not is_chat_admin(role) and requested.get("user_id") != user.pk:
        return 403, {"error": "chat_admin_or_creator_required"}
    if row.slack_archived:
        return 200, {"archived": True, "channel_id": room_id}
    try:
        token = _bot_token()
        try:
            _call("conversations.archive", token, {"channel": row.slack_channel_id})
        except SlackRefused as exc:
            if exc.code == "not_in_channel":
                _call("conversations.join", token, {"channel": row.slack_channel_id})
                _call("conversations.archive", token, {"channel": row.slack_channel_id})
            elif exc.code != "already_archived":
                raise
    except SlackRefused as exc:
        logger.warning("slack_channel_mirror_archive_refused error=%s", exc.code)
        if exc.code in {"cant_archive_general", "cant_archive_required"}:
            return 409, {"error": exc.code}
        return 503, {"error": "slack_permission_missing" if exc.code in _SCOPE_ERRORS | {
            "bridge_bot_not_configured"} else "slack_unavailable"}
    except http_client.RequestException as exc:
        logger.warning("slack_channel_mirror_archive_failed error=%s", type(exc).__name__)
        return 503, {"error": "slack_unavailable"}

    from integrations.services.community_bridge import member_channels

    # Slack also sends channel_archive; recording it now just makes the room
    # follow without waiting for the event. Both paths are idempotent.
    member_channels.mark_source_reduction(
        row.slack_workspace_id, row.slack_channel_id, reason="archived", event_observed_at=timezone.now(),
    )
    try:
        member_channels.sync_room(row.pk, reduction_only=True)
    except Exception as exc:  # The reduction worker retries it.
        logger.warning("slack_channel_mirror_room_archive_deferred error=%s", type(exc).__name__)
    return 200, {"archived": True, "channel_id": room_id}


class _Base(APIView):
    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (CommunityChatScopedThrottle,)
    community_chat_throttle_scope = "community_chat_slack_channels"

    @staticmethod
    def _respond(status, body):
        response = Response(body, status=status)
        response["Cache-Control"] = "no-store"
        return response


class SlackChannelsView(_Base):
    """``GET`` says whether shared channels are on; ``POST`` creates one."""

    def get(self, request):
        return self._respond(200, {
            "enabled": enabled(),
            "slack_linked": creator_grant(request.user) is not None,
        })

    def post(self, request):
        if not enabled():
            return self._respond(409, {"error": "slack_channel_mirror_disabled"})
        data = request.data if isinstance(request.data, dict) else {}
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            return self._respond(400, {"error": "invalid_channel_name"})
        purpose = data.get("purpose") if isinstance(data.get("purpose"), str) else ""
        return self._respond(*create_channel(request.user, name=name, purpose=purpose))


class SlackChannelStatusView(_Base):
    def get(self, request, slack_channel_id):
        if not re.fullmatch(r"C[A-Z0-9]{2,23}", slack_channel_id or ""):
            return self._respond(400, {"error": "invalid_slack_channel"})
        return self._respond(*channel_status(slack_channel_id))


class SlackChannelArchiveView(_Base):
    def post(self, request):
        if not enabled():
            return self._respond(409, {"error": "slack_channel_mirror_disabled"})
        data = request.data if isinstance(request.data, dict) else {}
        try:
            room_id = str(uuid.UUID(str(data.get("channel_id", ""))))
        except ValueError:
            return self._respond(400, {"error": "invalid_channel_id"})
        role = account_chat_role(
            request.user, request.community_chat_public_key, request.community_chat_installation_id,
        )
        return self._respond(*archive_channel(request.user, role, room_id))
