"""Admin status, enable/disable toggle, and grant revocation for MLAI Projects MCP."""
from __future__ import annotations

import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from roo.permissions import mlai_admin_role
from startup_updates.mcp import oauth
from startup_updates.mcp.config import (
    CAPABILITIES,
    PROJECTS_ADMIN_CONFIG_CACHE_KEY,
    PROJECTS_SCOPES,
    availability,
    client_catalog,
    mlai_url,
    projects_mcp_admin_state,
    projects_mcp_enabled,
    public_base,
)

from . import mcp_relay
from .admin_access import AdminError

logger = logging.getLogger(__name__)
AUDIT_TARGET = "projects_mcp"


class ProjectsMcpAdminError(Exception):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


def _require_projects_admin(actor) -> None:
    if mlai_admin_role(actor) not in {"admin", "superuser"}:
        raise AdminError()


def _relay_configured() -> tuple[bool, str | None]:
    try:
        mcp_relay.configuration()
        return True, None
    except PermissionDenied as exc:
        return False, str(exc.detail)


def _audit(actor, change: str, detail: dict) -> None:
    """Emit structured audit log and persist CrmAuditEvent when the database is available."""
    logger.info("admin.projects_mcp.%s actor_id=%s detail=%s", change, getattr(actor, "pk", None), detail)
    try:
        from crm.models import CrmAuditEvent

        if getattr(actor, "pk", None) and hasattr(actor, "_state"):
            CrmAuditEvent.objects.create(
                actor=actor,
                action=CrmAuditEvent.Action.EDIT,
                target_type=AUDIT_TARGET,
                detail={"change": change, **detail},
            )
    except Exception:
        # Never block emergency disable/revocation on audit table unavailability.
        logger.debug("admin.projects_mcp.%s database audit skipped", change)


def _active_grants() -> list[dict]:
    live_grants = oauth.list_projects_grants()
    if not live_grants:
        return []
    user_ids = {grant["user_id"] for grant in live_grants if grant.get("user_id") is not None}
    users = {
        user.pk: user
        for user in get_user_model().objects.filter(pk__in=user_ids).only("id", "email", "first_name", "last_name")
    }
    rows = []
    for grant in live_grants:
        user = users.get(grant.get("user_id"))
        full_name = ""
        if user is not None:
            full_name = f"{getattr(user, 'first_name', '')} {getattr(user, 'last_name', '')}".strip()
        rows.append(
            {
                "id": grant["id"],
                "clientName": grant.get("clientName") or "AI assistant",
                "redirectOrigin": grant.get("redirectOrigin") or "",
                "userEmail": getattr(user, "email", "") if user is not None else "",
                "userName": full_name or (getattr(user, "email", "") if user is not None else ""),
                "scopes": [scope for scope in (grant.get("scopes") or []) if scope in PROJECTS_SCOPES],
                "projectTeams": [
                    {"id": team.get("id", ""), "name": team.get("name", ""), "role": team.get("role", "")}
                    for team in (grant.get("project_teams") or [])
                    if isinstance(team, dict)
                ],
                "createdAt": grant.get("createdAt") or "",
                "expiresAt": grant.get("expiresAt") or 0,
            }
        )
    rows.sort(key=lambda row: row["createdAt"], reverse=True)
    return rows


def get_status(actor) -> dict:
    """Return Projects MCP readiness, toggle state, client setup, and active grants."""
    _require_projects_admin(actor)
    mcp_available, mcp_reason = availability(mlai_url())
    relay_ok, relay_reason = _relay_configured()
    state = projects_mcp_admin_state()
    override = state.get("enabled") if isinstance(state.get("enabled"), bool) else None
    scopes = [
        {"id": item["id"], "title": item["title"], "description": item["description"], "scopes": item["scopes"]}
        for item in CAPABILITIES
        if set(item["scopes"]) & PROJECTS_SCOPES
    ]
    return {
        "enabled": projects_mcp_enabled(),
        "defaultEnabled": bool(getattr(settings, "MLAI_MCP_PROJECTS_ENABLED", False)),
        "adminOverride": override,
        "mcpAvailable": mcp_available,
        "mcpReason": mcp_reason,
        "relayConfigured": relay_ok,
        "relayReason": relay_reason,
        "mcpUrl": mlai_url(),
        "authorizationUrl": (public_base() + "/mcp/oauth/authorize") if mcp_available else None,
        "clients": client_catalog(),
        "scopes": scopes,
        "activeGrants": _active_grants(),
        "updatedAt": state.get("updatedAt"),
        "updatedBy": state.get("updatedBy"),
    }


def set_enabled(actor, enabled) -> dict:
    """Enable or disable Projects MCP access across OAuth consent and tool execution."""
    _require_projects_admin(actor)
    if not isinstance(enabled, bool):
        raise ProjectsMcpAdminError("invalid_enabled_flag", status=400)
    previous = projects_mcp_enabled()
    actor_label = (
        f"{getattr(actor, 'first_name', '')} {getattr(actor, 'last_name', '')}".strip()
        or getattr(actor, "email", "")
        or str(actor.pk)
    )
    cache.set(
        PROJECTS_ADMIN_CONFIG_CACHE_KEY,
        {
            "enabled": enabled,
            "updatedAt": timezone.now().isoformat(),
            "updatedBy": actor_label,
        },
        timeout=None,
    )
    _audit(actor, "toggle", {"before": previous, "after": enabled})
    return get_status(actor)


def revoke_grant(actor, grant_id) -> dict:
    """Revoke one active Projects MCP grant immediately."""
    _require_projects_admin(actor)
    if not isinstance(grant_id, str) or not grant_id.strip() or len(grant_id) > 255:
        raise ProjectsMcpAdminError("invalid_grant_id", status=400)
    grant = oauth.get_projects_grant(grant_id)
    if grant is None:
        raise ProjectsMcpAdminError("grant_not_found", status=404)
    oauth.revoke_grant(grant_id)
    _audit(
        actor,
        "revoke_grant",
        {"grant_id": grant_id, "target_user_id": grant.get("user_id"), "client": grant.get("clientName")},
    )
    return get_status(actor)
