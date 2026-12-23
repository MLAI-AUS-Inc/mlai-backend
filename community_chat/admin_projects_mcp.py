"""Admin status, enable/disable toggle, and grant revocation for MLAI Projects MCP."""
from __future__ import annotations

import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from roo.permissions import mlai_admin_role
from startup_updates.mcp import oauth
from startup_updates.mcp.config import (
    CAPABILITIES,
    PROJECTS_ADMIN_CONFIG_CACHE_KEY,
    PROJECTS_ADMIN_GRANTS_CACHE_KEY,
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


def _active_grants() -> list[dict]:
    grant_ids = cache.get(PROJECTS_ADMIN_GRANTS_CACHE_KEY) or []
    if not isinstance(grant_ids, list) or not grant_ids:
        return []
    now = time.time()
    live_ids = []
    live_grants = []
    user_ids = set()
    for grant_id in grant_ids:
        grant = cache.get(oauth.key("grant", grant_id))
        if (
            not isinstance(grant, dict)
            or grant.get("revoked")
            or cache.get(oauth.key("revoked", grant_id))
            or grant.get("expiresAt", 0) <= now
            or not (set(grant.get("scopes") or []) & PROJECTS_SCOPES)
        ):
            continue
        try:
            oauth.valid_grant(grant_id)
        except (AuthenticationFailed, PermissionDenied):
            continue
        live_ids.append(grant_id)
        live_grants.append(grant)
        if grant.get("user_id") is not None:
            user_ids.add(grant["user_id"])
    if len(live_ids) != len(grant_ids):
        cache.set(PROJECTS_ADMIN_GRANTS_CACHE_KEY, live_ids, timeout=oauth.INDEX_TTL)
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
    return get_status(actor)


def revoke_grant(actor, grant_id) -> dict:
    """Revoke one active Projects MCP grant immediately."""
    _require_projects_admin(actor)
    if not isinstance(grant_id, str) or not grant_id.strip() or len(grant_id) > 255:
        raise ProjectsMcpAdminError("invalid_grant_id", status=400)
    grant = cache.get(oauth.key("grant", grant_id))
    if not isinstance(grant, dict) or not (set(grant.get("scopes") or []) & PROJECTS_SCOPES):
        raise ProjectsMcpAdminError("grant_not_found", status=404)
    oauth.revoke_grant(grant_id)
    existing = cache.get(PROJECTS_ADMIN_GRANTS_CACHE_KEY) or []
    if isinstance(existing, list) and grant_id in existing:
        cache.set(
            PROJECTS_ADMIN_GRANTS_CACHE_KEY,
            [item for item in existing if item != grant_id],
            timeout=oauth.INDEX_TTL,
        )
    return get_status(actor)
