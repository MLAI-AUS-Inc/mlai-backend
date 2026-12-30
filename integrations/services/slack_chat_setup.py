"""Chat's signed Slack import handoff and its content-free, temporary result."""
import logging
import re
from urllib.parse import urlencode

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

FLOW = "community_chat_import"
MODERATION_FLOW = "community_chat_moderation"
MODERATION_KEY = "_chat_moderation_v1"
MODERATION_SCOPES = ("channels:read", "chat:write")
ERRORS = {
    "device": "Verify this device in MLAI Chat before connecting Slack.",
    "identity_conflict": "This Slack account doesn’t match the existing link. Check the signed-in accounts before reconnecting.",
    "permissions": "Reconnect Slack and allow the requested permissions.",
    "other": "Slack setup didn’t finish. Check your connection and try again.",
}
logger = logging.getLogger(__name__)


def result_key(user_id):
    return f"chat-slack-activation:v1:{user_id}"


def record_result(user_id, reason=None):
    """Keep only a short-lived diagnostic for the original app polling after OAuth."""
    try:
        if reason is None:
            cache.delete(result_key(user_id))
        elif reason in ERRORS:
            cache.set(result_key(user_id), reason, timeout=600)
    except Exception:
        # Diagnostics are never authority. A cache outage cannot undo OAuth.
        logger.warning("Slack setup diagnostic unavailable")


def last_error(user_id):
    try:
        reason = cache.get(result_key(user_id))
    except Exception:
        return None
    return reason if isinstance(reason, str) and reason in ERRORS else None


def error_url(reason):
    code = reason if reason in ERRORS else "other"
    return settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/") + "/home?" + urlencode(
        {"slack": "error", "slack_error": code}
    )


def session_current(user_id, session_id, *, moderation=False):
    """Check the initiating Chat session, including installation and role for moderation."""
    from community_chat.account_sessions import _valid_session
    from community_chat.models import CommunityChatAccountSession
    from community_chat.onboarding import has_community_access
    from integrations.services.slack_member_devices import member_device_key_allowed

    if not session_id:
        # Existing non-session API clients still require a verified owner device
        # in activate_connection. They have no browser session to revalidate.
        return not moderation
    session = CommunityChatAccountSession.objects.select_related("user").filter(
        user_id=user_id, pk=session_id,
    ).first()
    if not _valid_session(session, timezone.now()) or not has_community_access(session.user):
        return False
    if moderation:
        from community_chat.permissions import can_delete_channel_messages, has_verified_installation
        return (has_verified_installation(session.user, session.public_key, session.installation_id)
                and can_delete_channel_messages(session.user))
    return member_device_key_allowed(user_id, session.public_key)


def moderation_stamp(user, workspace, subject, generation):
    """Bind a delete-only user credential to its owner, without creating a bridge identity."""
    return {"user_id": user.pk, "workspace": workspace, "actor": subject, "generation": generation}


def check_moderation_owner(user, workspace, subject):
    """Reject stale, unowned or conflicting records on OAuth and before a delete."""
    from integrations.models import CommunityBridgeIdentityLink
    from roo.models import PointsAdmin
    from .slack_dm_mirror import SlackSetupError

    check_owner(user, workspace, subject)
    if (workspace != getattr(settings, "MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID", "")
            or CommunityBridgeIdentityLink.objects.filter(slack_workspace_id=workspace, slack_user_id=subject)
            .exclude(user_id=user.pk, revoked_at__isnull=True).exists()
            or PointsAdmin.objects.filter(is_active=True, user_id=user.pk, slack_user_id__regex=r"^[UW][A-Z0-9]+$")
            .exclude(slack_user_id=subject).exists()
            or PointsAdmin.objects.filter(is_active=True, slack_user_id=subject, user_id__isnull=False)
            .exclude(user_id=user.pk).exists()):
        raise SlackSetupError("identity_conflict")


def validate_identity(user, token):
    """Reject foreign Slack ownership before saving a Chat OAuth credential."""
    from .slack_dm_mirror import REQUIRED_SCOPES, SlackSetupError
    from .external_connectors import _as_scope_list

    team, actor = token.get("team"), token.get("authed_user")
    if (not isinstance(team, dict) or not isinstance(actor, dict)
            or not isinstance(actor.get("access_token"), str) or not actor["access_token"].strip()
            or not REQUIRED_SCOPES.issubset(_as_scope_list(actor.get("scope")))):
        raise SlackSetupError("permissions")
    check_owner(user, team.get("id"), actor.get("id"))


def check_owner(user, workspace, subject):
    """Do not adopt another owner's grant, identity or confirmed account by email."""
    from core.actor_ids import is_internal_actor_id
    from core.models import SlackFounderAccountLink, User
    from integrations.models import CommunityBridgeIdentityLink, SlackDmMirrorGrant
    from .slack_dm_mirror import SlackSetupError

    expected = str(getattr(settings, "MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID", "") or "").strip()
    if (not isinstance(workspace, str) or not re.fullmatch(r"T[A-Z0-9]{1,99}", workspace)
            or expected and workspace != expected
            or not isinstance(subject, str) or not re.fullmatch(r"[UW][A-Z0-9]{1,99}", subject)):
        raise SlackSetupError("identity_conflict")
    identity = dict(slack_workspace_id=workspace, slack_user_id=subject)
    if (SlackDmMirrorGrant.objects.filter(**identity).exclude(user_id=user.pk).exists()
            or CommunityBridgeIdentityLink.objects.filter(**identity, user_id__isnull=False)
            .exclude(user_id=user.pk).exists()
            or CommunityBridgeIdentityLink.objects.filter(slack_workspace_id=workspace, user_id=user.pk)
            .exclude(slack_user_id=subject).exists()):
        raise SlackSetupError("identity_conflict")

    # A verified founder link can associate two account records. A legacy
    # placeholder by itself cannot authenticate to Chat or prove ownership.
    explicit = SlackFounderAccountLink.objects.filter(founder_user_id=user.pk).values_list(
        "slack_user__slack_id", flat=True,
    ).first()
    assigned = explicit or user.slack_id
    if (assigned and not is_internal_actor_id(assigned) and assigned != subject
            or User.objects.filter(slack_id=subject).exclude(pk=user.pk)
            .exclude(slack_founder_account_link__founder_user_id=user.pk)
            .exclude(email__iendswith="@slack.placeholder.com", slack_founder_account_link__isnull=True).exists()):
        raise SlackSetupError("identity_conflict")


def validate_connection(user, connection):
    """Apply the same workspace and identity checks when reusing an OAuth grant."""
    from .slack_dm_mirror import SlackSetupError, _connection_identity
    from .slack_oauth_authority import connection_slack_oauth_generation, current_slack_oauth_generation

    if (connection.user_id != user.pk or not connection.access_token
            or (connection.provider_metadata or {}).get("token_source") == "bot"
            or connection_slack_oauth_generation(connection) != current_slack_oauth_generation(user.pk)):
        raise SlackSetupError("permissions")
    check_owner(user, *_connection_identity(connection))


def import_options(next_url):
    """Accept only the exact Chat return destinations issued for a history choice."""
    base = settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/")
    for days in (7, 30, 0):
        expected = f"{base}/home?slack=connected&slack_history_days={days}&slack_private_channels=1"
        if next_url in (expected, expected + "&slack_inventory=1"):
            return days, next_url != expected
    return None


def import_state(state):
    """Classify signed Chat returns, including expired states, without granting authority."""
    from django.core import signing
    from .external_connectors import CONNECTOR_OAUTH_STATE_SIGNING_SALT
    try:
        payload = signing.loads(str(state or ""), salt=CONNECTOR_OAUTH_STATE_SIGNING_SALT)
    except (signing.BadSignature, TypeError, ValueError):
        return False
    return bool(isinstance(payload, dict) and payload.get("provider") == "slack"
                and payload.get("flow") == FLOW)
