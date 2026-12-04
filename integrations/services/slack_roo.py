"""The first-party Public Roo exception to the private mirror's bot filter."""

import re
from urllib.parse import urlparse

from django.conf import settings


# Both IDs are public identities of the first-party MLAI deployments.
_MLAI_ROO_SLACK = ("T05N9C1QSJC", "U090FV0GTT4")
_MLAI_ROO_POINTS_PUBLIC_KEY = "63fe6522b0a34e8099f86b34758f8622fce0f126830f902582c2aa17202bce9f"


def public_roo_endpoint(path):
    """Return the configured internal Public Roo endpoint and service credential."""
    base = str(getattr(settings, "ROO_SERVICE_URL", "") or "").rstrip("/")
    key = str(getattr(settings, "ROO_INTERNAL_MENTION_API_KEY", "") or "").strip()
    parsed = urlparse(base)
    if (not key or parsed.scheme not in {"https", "http"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        return None
    return base + path, key


def public_roo_command_endpoint():
    """Expose the member command route only after its downstream release."""
    if settings.COMMUNITY_CHAT_ROO_PRIVATE_COMMANDS_ENABLED:
        return public_roo_endpoint("/api/chat-command")
    return None


def public_roo_target():
    """Return the operator-configured MLAI Slack identity, never a name match."""
    workspace = str(
        getattr(settings, "COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID", "") or ""
    ).strip()
    user = str(getattr(settings, "COMMUNITY_CHAT_ROO_SLACK_USER_ID", "") or "").strip()
    if (
        urlparse(settings.COMMUNITY_CHAT_RELAY_URL).hostname == "chat.mlai.au"
        and re.fullmatch(r"T[A-Z0-9]+", workspace)
        and re.fullmatch(r"[UW][A-Z0-9]+", user)
    ):
        return workspace, user
    return None


def public_roo_points_alias(workspace_id):
    """Return the Roo Points relay key that can address this workspace's Roo."""
    target = public_roo_target()
    if target is None or target[0] != workspace_id:
        return None
    key = getattr(settings, "COMMUNITY_CHAT_ROO_POINTS_PUBLIC_KEY", None)
    if key is None and target == _MLAI_ROO_SLACK:
        key = _MLAI_ROO_POINTS_PUBLIC_KEY
    key = (key or "").strip().lower()
    return key if re.fullmatch(r"[0-9a-f]{64}", key) else None


def is_public_roo_user(user, *, workspace_id):
    """Validate Slack's fetched bot profile before opening its one-to-one DM."""
    target = public_roo_target()
    return bool(
        target
        and target == (workspace_id, str(user.get("id") or ""))
        and str(user.get("team_id") or user.get("team") or "") == workspace_id
        and user.get("is_bot") is True
        and not user.get("deleted")
        and not user.get("is_stranger")
    )


def is_public_roo_reply(
    message, *, workspace_id, conversation_id, allow_channels=False
):
    """Accept only Roo-authored replies in a verified Slack direct conversation.

    The caller must still enforce the owner grant and exact participant boundary.
    Private channel callers must additionally verify the conversation type and
    refresh Slack membership before routing. Other bots remain excluded.
    """
    target = public_roo_target()
    return bool(
        target
        and target == (workspace_id, str(message.get("user") or ""))
        and re.fullmatch(
            r"[DCG][A-Z0-9]+" if allow_channels else r"D[A-Z0-9]+",
            str(conversation_id or ""),
        )
    )


def is_accepted_agent_reply(message, *, workspace_id, conversation_id, allow_channels=False):
    """Public Roo or an owner-configured Slack agent bot (``slack_agent_bots``).

    Both keep the caller's owner-grant and participant-boundary checks.
    """
    from integrations.services.slack_agent_bots import is_agent_bot_reply

    return is_public_roo_reply(
        message, workspace_id=workspace_id, conversation_id=conversation_id,
        allow_channels=allow_channels,
    ) or is_agent_bot_reply(
        message, workspace_id=workspace_id, conversation_id=conversation_id,
        allow_channels=allow_channels,
    )


def ai_recipient_user_ids(workspace_id):
    """Every AI bot member ID whose presence in a conversation requires AI consent."""
    from integrations.services.slack_agent_bots import workspace_bot_user_ids

    target = public_roo_target()
    ids = set(workspace_bot_user_ids(workspace_id))
    if target and target[0] == workspace_id:
        ids.add(target[1])
    return ids
