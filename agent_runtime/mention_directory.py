"""Agents members can tag, for the on-device @ list.

Personal Dots and community agents in this deployment's MLAI Chat community.
Each row says who owns the agent and what it does when someone other than the
owner tags it, so the app can mark it as an agent before anyone sends.

Rows are the same for every member, so one cached list serves everyone. Any
change to an installation or its grant clears it (see ``apps.py``).
Switched by ``AGENT_RUNTIME_MENTION_DIRECTORY_AGENTS`` (default off).
"""

import re

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import PermissionDenied, ValidationError

CACHE_KEY = "agent-runtime:mention-directory-agents:v1"
CACHE_SECONDS = 300
MAX_AGENTS = 500
HEX_KEY = re.compile(r"^[0-9a-f]{64}$")

# What happens when someone other than the owner tags the agent.
OWNER_ONLY = "owner_only"  # a short fixed reply saying only the owner can use it
SILENT = "silent"  # no reply at all
PUBLIC_REPLY = "public_reply"  # answers anyone in a public thread


def enabled():
    return bool(getattr(settings, "AGENT_RUNTIME_MENTION_DIRECTORY_AGENTS", False))


def clear_cache(*_args, **_kwargs):
    cache.delete(CACHE_KEY)


def community_id():
    """This deployment's Chat community, from trusted configuration only."""
    from . import native_sources

    try:
        identifier, _ = native_sources.community_for_relay(getattr(settings, "COMMUNITY_CHAT_RELAY_URL", ""))
    except (PermissionDenied, ValidationError, DjangoPermissionDenied, DjangoValidationError):
        return None
    return identifier


def taggable_agents():
    """The cached agent rows, or an empty list when switched off or unconfigured."""
    if not enabled():
        return []
    rows = cache.get(CACHE_KEY)
    if isinstance(rows, list):
        return rows
    community = community_id()
    rows = build_rows(community) if community else []
    cache.set(CACHE_KEY, rows, timeout=CACHE_SECONDS)
    return rows


def _owner_name(owner):
    from community_chat.serializers import display_name_for_user

    name = " ".join(str(display_name_for_user(owner) or "").split())[:80]
    return "" if name == "MLAI member" else name


def _owner_keys(owner, fallback):
    from . import native_sources

    try:
        keys = list(native_sources.verified_devices(owner).values_list("public_key", flat=True))
    except (PermissionDenied, DjangoPermissionDenied):
        return []
    keys = [key for key in keys if isinstance(key, str) and HEX_KEY.fullmatch(key)]
    if fallback and HEX_KEY.fullmatch(fallback) and fallback not in keys:
        keys.insert(0, fallback)
    return sorted(set(keys), key=keys.index)


def _channel(grant, community):
    from . import native_sources

    if grant is None or len(grant.resources or []) != 1:
        return None
    try:
        resource_community, channel = native_sources.parse_resource(grant.resources[0])
    except (ValidationError, DjangoValidationError):
        return None
    return channel if resource_community == community else None


def build_rows(community):
    from django.utils import timezone

    from . import community as shared
    from . import native_guest
    from .models import AgentGrant, AgentInstallation
    from .native_installations import current_handle, current_picture

    now = timezone.now()
    installations = (AgentInstallation.objects.select_related("owner", "owner_device")
                     .filter(community_id=community, is_active=True, state="active",
                             suspended_at__isnull=True, public_key__isnull=False,
                             app_id__in=("openai-dot", shared.APP_ID))
                     .order_by("name", "pk")[:MAX_AGENTS])
    guest_reply = OWNER_ONLY if native_guest.enabled() else SILENT
    rows = []
    for installation in installations:
        owner = installation.owner
        if not owner.is_active or not HEX_KEY.fullmatch(installation.public_key or ""):
            continue
        # Never list an agent whose profile was never published to Chat.
        if not installation.profile_events:
            continue
        grant = (AgentGrant.objects.filter(installation=installation, revoked_at__isnull=True, expires_at__gt=now)
                 .order_by("-created_at").first())
        if grant is None:
            continue
        is_community = installation.app_id == shared.APP_ID
        owner_key = installation.owner_device.public_key if installation.owner_device_id else ""
        row = {
            "pubkey": installation.public_key,
            "display_name": " ".join(str(installation.name or "").split())[:120] or "Agent",
            "handle": (current_handle(installation) or "").split("@", 1)[0],
            "avatar_url": "" if is_community else (current_picture(installation) or ""),
            "kind": "agent",
            "agent_kind": "community_agent" if is_community else "personal_dot",
            "owner_name": _owner_name(owner),
            "owner_pubkeys": _owner_keys(owner, owner_key),
            "guest_reply": PUBLIC_REPLY if is_community else guest_reply,
        }
        if is_community:
            channel = _channel(grant, community)
            if channel is None:
                continue
            row["channel_ids"] = [channel]
        rows.append(row)
    rows.sort(key=lambda row: (row["display_name"].casefold(), row["pubkey"]))
    return rows
