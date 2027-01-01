"""
Points permissions helper module.
Provides authorization checks for points system operations.
"""
from typing import Optional
from functools import wraps
import hmac
import re
from django.conf import settings
from rest_framework.permissions import BasePermission
from .models import PointsAdmin


FULL_POINTS_ADMIN_ROLES = ("admin", "committee", "portfolio_lead")
COWORKING_REPORT_ROLES = (*FULL_POINTS_ADMIN_ROLES, "partner")
LUMA_EXPORT_ROLES = ("admin", "committee", "partner")
COMMITTEE_CANDIDATE_EMAIL_ROLES = ("admin", "committee")
MLAI_ADMIN_ROLES = ("admin", "committee")


def _clean_slack_id(slack_id: str) -> str:
    return str(slack_id or "").strip()


def _is_bootstrap_admin(slack_id: str) -> bool:
    bootstrap_admins = getattr(settings, 'POINTS_BOOTSTRAP_ADMIN_SLACK_IDS', [])
    return slack_id in bootstrap_admins


def _active_admin_with_role_exists(slack_id: str, allowed_roles: tuple[str, ...]) -> bool:
    return PointsAdmin.objects.filter(
        slack_user_id=slack_id,
        is_active=True,
        role__in=allowed_roles,
    ).exists()


def is_points_admin(slack_id: str) -> bool:
    """
    Check if a Slack user ID is an active full Points Admin.
    
    Args:
        slack_id: The Slack user ID to check
        
    Returns:
        True if the user is an active full admin, False otherwise
    """
    slack_id = _clean_slack_id(slack_id)
    if not slack_id:
        return False
    
    # Check bootstrap admins first (always active)
    if _is_bootstrap_admin(slack_id):
        return True
    
    # Check database
    return _active_admin_with_role_exists(slack_id, FULL_POINTS_ADMIN_ROLES)


def is_points_admin_user(user) -> bool:
    """
    Check whether an authenticated web user is an active full Points Admin.

    Unlike :func:`is_points_admin` (keyed on Slack ID), this resolves admin
    status from the ``PointsAdmin.user`` FK so the web app can gate features by
    the logged-in account (e.g. the Vibe Raising admin dashboard). Django
    superusers are always treated as admins.

    Note: this relies on ``PointsAdmin.user`` being linked. Rows where ``user``
    is null (the historical default, since the points system is keyed on Slack
    ID) will not match -- run ``manage.py link_points_admins_to_users`` to
    backfill the FK.
    """
    if not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False):
        return True
    return PointsAdmin.objects.filter(
        user=user,
        is_active=True,
        role__in=FULL_POINTS_ADMIN_ROLES,
    ).exists()


def coworking_checkin_role(slack_id: str, *, allow_account_lookup: bool = True) -> Optional[str]:
    return active_slack_roster_role(slack_id, allow_account_lookup=allow_account_lookup)


def active_slack_roster_role(slack_id: str, *, allow_account_lookup: bool = True) -> Optional[str]:
    """Current roster role for a verified workspace actor. Callers must apply their own role allowlist.

    An explicit Slack row takes precedence, including a removal or demotion.
    Users and teams can also grant a role before the account links Slack.
    Resolve those account-only rows at request time without copying grants.
    """
    from django.contrib.auth import get_user_model
    from integrations.models import CommunityBridgeIdentityLink

    if not re.fullmatch(r"[UW][A-Z0-9]+", slack_id or "") or slack_id in {
        getattr(settings, "SLACK_BRIDGE_BOT_USER_ID", ""),
        getattr(settings, "COMMUNITY_CHAT_ROO_SLACK_USER_ID", ""),
    }:
        return None

    row = PointsAdmin.objects.select_related("user").filter(slack_user_id=slack_id).first()
    if row is not None:
        if not row.is_active:
            return None
        if row.user_id and (not row.user.is_active or row.user.slack_id not in (None, "", slack_id)):
            return None
        return row.role

    if not allow_account_lookup:
        return None
    user = get_user_model().objects.filter(slack_id=slack_id).first()
    workspace = getattr(settings, "COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID", "")
    if workspace:
        link = CommunityBridgeIdentityLink.objects.select_related("user").filter(
            slack_workspace_id=workspace, slack_user_id=slack_id,
            verified_at__isnull=False, revoked_at__isnull=True, user__isnull=False,
        ).first()
        if link is not None:
            if user is not None and user.pk != link.user_id:
                return None
            user = link.user
    if user is None or not user.is_active or user.slack_id not in (None, "", slack_id):
        return None
    return PointsAdmin.objects.filter(
        user=user, slack_user_id=f"account:{user.community_chat_profile_id}", is_active=True,
    ).values_list("role", flat=True).first()


def mlai_admin_role(user) -> Optional[str]:
    """'superuser', 'admin' or 'committee' for an active account, else None.

    Keyed on ``PointsAdmin.user`` (Admin → Users and teams links it).
    Portfolio leads and partners are excluded: the admin area holds contact PII.
    Slack-ID-only bootstrap admins don't count either; there is no account to
    key on.
    """
    if not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return None
    if getattr(user, "is_superuser", False):
        return "superuser"
    return (
        PointsAdmin.objects.filter(user=user, is_active=True, role__in=MLAI_ADMIN_ROLES)
        .order_by("role")
        .values_list("role", flat=True)
        .first()
    )


def is_mlai_admin_user(user) -> bool:
    """Whether the account may use MLAI Chat's Admin area (see ``mlai_admin_role``)."""
    return mlai_admin_role(user) is not None


def can_generate_coworking_reports(slack_id: str) -> bool:
    """
    Check if a Slack user ID can generate coworking reports.

    Partners are report-only admins: they can access coworking reports but
    cannot award points, approve requests, manage rewards, or administer tasks.
    """
    slack_id = _clean_slack_id(slack_id)
    if not slack_id:
        return False

    if _is_bootstrap_admin(slack_id):
        return True

    return _active_admin_with_role_exists(slack_id, COWORKING_REPORT_ROLES)


def can_read_coworking_report_in_channel(
    slack_id: str, slack_team_id: str, slack_channel_id: str,
) -> bool:
    """Match the report-only chat grant; callers must also require strict Roo auth.

    Roo supplies this scope from a verified Slack event, never model parameters.
    Empty or malformed configuration disables the additional grant.
    """
    team = str(getattr(settings, 'COWORKING_REPORT_SLACK_TEAM_ID', '') or '').strip()
    channel = str(getattr(settings, 'COWORKING_REPORT_SLACK_CHANNEL_ID', '') or '').strip()
    return bool(
        re.fullmatch(r'T[A-Z0-9]+', team)
        and re.fullmatch(r'[CG][A-Z0-9]+', channel)
        and re.fullmatch(r'[UW][A-Z0-9]+', slack_id)
        and slack_team_id == team
        and slack_channel_id == channel
    )


def can_export_luma_attendees(slack_id: str) -> bool:
    """
    Check if a Slack user ID can export Luma attendee data.

    Luma attendee data contains PII, so this uses an explicit role allowlist
    rather than the broader full-admin helper.
    """
    slack_id = _clean_slack_id(slack_id)
    if not slack_id:
        return False

    if _is_bootstrap_admin(slack_id):
        return True

    return _active_admin_with_role_exists(slack_id, LUMA_EXPORT_ROLES)


def can_list_committee_candidate_emails(slack_id: str) -> bool:
    """Allow active admin and committee roles to access candidate emails."""
    slack_id = _clean_slack_id(slack_id)
    if not slack_id:
        return False

    return _active_admin_with_role_exists(slack_id, COMMITTEE_CANDIDATE_EMAIL_ROLES)


def is_points_super_admin(slack_id: str, slack_team_id: str = "") -> bool:
    """Match the configured Slack manager and workspace, independently of Django roles."""
    user = getattr(settings, 'POINTS_SUPER_ADMIN_SLACK_ID', '')
    team = getattr(settings, 'POINTS_SUPER_ADMIN_SLACK_TEAM_ID', '')
    return bool(
        isinstance(user, str)
        and isinstance(team, str)
        and re.fullmatch(r'[UW][A-Z0-9]+', user)
        and re.fullmatch(r'T[A-Z0-9]+', team)
        and slack_id == user
        and slack_team_id == team
    )


def get_admin_role(slack_id: str) -> Optional[str]:
    """
    Get the role of a Points Admin by Slack ID.
    
    Args:
        slack_id: The Slack user ID
        
    Returns:
        Role string ('admin', 'committee', 'portfolio_lead', 'partner') or None if not admin
    """
    slack_id = _clean_slack_id(slack_id)
    if not slack_id:
        return None
    
    # Bootstrap admins are always 'admin' role
    if _is_bootstrap_admin(slack_id):
        return 'admin'
    
    try:
        admin = PointsAdmin.objects.get(slack_user_id=slack_id, is_active=True)
        return admin.role
    except PointsAdmin.DoesNotExist:
        return None


def require_admin(func):
    """
    Decorator to enforce admin-only access for service functions.
    
    The decorated function must accept `requester_slack_id` as a keyword argument.
    Raises PermissionError if the requester is not an admin.
    """
    @wraps(func)
    def wrapper(*args, **kwargs):
        requester_slack_id = kwargs.get('requester_slack_id')
        if not requester_slack_id:
            raise PermissionError("requester_slack_id is required")
        
        if not is_points_admin(requester_slack_id):
            raise PermissionError(f"User {requester_slack_id} is not authorized for this action")
        
        return func(*args, **kwargs)
    
    return wrapper


class PermissionDeniedError(Exception):
    """Raised when a user attempts an action they're not authorized for."""
    pass


class InsufficientBalanceError(Exception):
    """Raised when a user doesn't have enough points for an operation."""
    pass


class IdempotencyConflictError(Exception):
    """Raised when a transaction key is reused for a different operation."""
    pass


class HasChatBoostServiceToken(BasePermission):
    """The Chat relay's dedicated, debit-capable boost charge credential.

    It is never an account token. A token shorter than 32 bytes, or one equal
    to the read-only relay role token, is refused, so the role credential can
    never charge a member.
    """

    def has_permission(self, request, view):
        expected = getattr(settings, "COMMUNITY_CHAT_BOOST_SERVICE_TOKEN", "")
        role = getattr(settings, "COMMUNITY_CHAT_ROLE_SERVICE_TOKEN", "")
        if len(expected.encode()) < 32 or hmac.compare_digest(expected.encode(), role.encode()):
            return False
        actual = request.headers.get("Authorization", "")
        return hmac.compare_digest(actual.encode(), f"Bearer {expected}".encode())
