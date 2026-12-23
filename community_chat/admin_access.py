"""Who may use MLAI Chat's Admin area, and which of its sections are switched on.

An MLAI admin is an active account with a linked, active ``roo.PointsAdmin``
row whose role is ``admin`` or ``committee``, or a superuser
(``roo.permissions.mlai_admin_role``). The request must also come from that
account's own verified, unrevoked device installation, so JWT-only web
sessions never qualify. Chat owner and admin appointments don't count.

This "admin" is unrelated to Django's ``/admin/`` site and to the relay's
``/api/admin/v1`` console.
"""

from __future__ import annotations

from django.conf import settings

from roo.models import CommitteePortfolioMembership
from roo.permissions import is_mlai_admin_user, mlai_admin_role

from .permissions import has_verified_installation


class AdminError(Exception):
    """The acting account isn't an MLAI admin; answered as 403 ``not_authorised``."""

    code = "not_authorised"
    status = 403
    extra: dict = {}

    def __init__(self):
        super().__init__(self.code)


def is_mlai_admin_request(request) -> bool:
    """An MLAI admin's session on that account's own verified installation."""

    return is_mlai_admin_installation(
        getattr(request, "user", None),
        getattr(request, "community_chat_public_key", None),
        getattr(request, "community_chat_installation_id", None),
    )


def is_mlai_admin_installation(user, public_key, installation_id) -> bool:
    """Require the same verified device and active MLAI role for Chat and MCP."""
    return bool(getattr(user, "is_authenticated", False) and user.is_active
                and has_verified_installation(user, public_key, installation_id)
                and is_mlai_admin_user(user))


def admin_sections(request) -> list[str]:
    """The Admin area's switched-on sections. Add future sections here."""

    # Imported here: ``crm.access`` imports this module for its gate.
    from crm.access import crm_enabled
    from crm.studio.access import actor_allowed

    sections = ["crm"] if crm_enabled() else []
    if settings.SOCIALS_ENABLED:
        from .socials import destinations_for

        if destinations_for(request.user):
            sections.append("socials")
    if settings.SHOP_ADMIN_ENABLED:
        sections.append("shop")
    if actor_allowed(request.user):
        sections.append("studio_sales")
    # Users and teams: every MLAI admin may see who else is one.
    sections.append("team")
    if getattr(settings, "MY_STARTUP_STAFF_CONSOLE_ENABLED", False) and getattr(request.user, "is_staff", False):
        sections.append("startups")
    sections += member_progress_capabilities(request.user)
    if monthly_checks_enabled(request.user):
        sections.append("monthly_update_checks")
    if badge_proposals_enabled(request.user):
        sections.append("badge_proposals")
    return sections


BADGE_PROPOSAL_ROLES = frozenset({"superuser", "admin", "committee"})


def badge_proposals_enabled(user) -> bool:
    """Badge proposals: on with the daily badge report, for MLAI admins who may approve badges."""
    return bool(getattr(settings, "COMMUNITY_CHAT_BADGES_DAILY_ENABLED", False)) and (
        mlai_admin_role(user) in BADGE_PROPOSAL_ROLES
    )


def member_progress_capabilities(user) -> list[str]:
    """Keep private location reporting within verified committee authorisation.

    Locations need an admin or superuser who is either enrolled by account in
    ``COMMUNITY_CHAT_MEMBER_PROGRESS_LOCATION_ACCOUNT_IDS`` or on the Community
    portfolio (an active membership of an active row).
    """
    if mlai_admin_role(user) not in {"admin", "superuser"}:
        return []
    sections = ["member_progress"]
    authorised = getattr(settings, "COMMUNITY_CHAT_MEMBER_PROGRESS_LOCATION_ACCOUNT_IDS", ())
    if str(user.pk) in authorised or CommitteePortfolioMembership.objects.filter(
        points_admin__user=user, points_admin__is_active=True, portfolio="community", ended_at__isnull=True,
    ).exists():
        sections.append("member_progress_locations")
    return sections


def require_mlai_admin(user) -> None:
    """Refuse a service call whose acting account isn't an MLAI admin.

    Service write functions call this first, so a caller that skips the views
    (a command, an agent tool or a task acting for someone) is still refused.
    """

    if not is_mlai_admin_user(user):
        raise AdminError()


def monthly_checks_enabled(user) -> bool:
    return mlai_admin_role(user) in {"admin", "superuser"}
