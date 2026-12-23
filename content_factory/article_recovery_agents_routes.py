"""Resolve the authenticated owner's existing private routes, never a provider named by a request."""

from __future__ import annotations

import re
from dataclasses import dataclass
from uuid import UUID

from django.conf import settings
from django.db.models import F, Q
from rest_framework.exceptions import APIException, PermissionDenied

from agent_runtime import (
    bridge_signin, dot_link, dot_matrix, dot_timeline, grok_routine_link, grok_routine_transport,
    native_providers, native_sources, private_inbox_link, private_inbox_transport,
)
from agent_runtime.models import AgentAuditEvent, AgentInstallation
from agent_runtime.policy import AgentPermissionDenied, canonical_hash
from community_chat.nostr import PUBLIC_KEY_RE


# No current connection advertises a permission or isolated task mechanism for
# repository access. These switches qualify private text guidance ONLY.
MODE = "steps"
PROVIDERS = {"openai-dot": "Dot", **{app: native_providers.PRIVATE_AGENTS[app].name
                                    for app in ("grok-bot", "meta-muse", "claude-duet")}}
MAX_INSTALLATIONS = 12
UNAVAILABLE = "Check your private agent connection in Apps & agents."


def enabled(app_id, *, direct=False):
    """Require a separately qualified transport for the optional direct Grok and Muse pilots."""
    providers = getattr(settings, "ARTICLES_RECOVERY_PROVIDERS", ())
    direct_apps = getattr(settings, "ARTICLES_RECOVERY_DIRECT_PROVIDERS", ())
    return (MODE == "steps" and getattr(settings, "ARTICLES_RECOVERY_SEND_ENABLED", False) is True
            and isinstance(providers, (list, tuple)) and app_id in providers and app_id in PROVIDERS
            and (not direct or app_id == "openai-dot"
                 or (app_id in {"grok-bot", "meta-muse"}
                     and isinstance(direct_apps, (list, tuple)) and app_id in direct_apps)))


def device_context(user, public_key):
    """A token is specific to the current verified device on the configured Chat community."""
    if not isinstance(public_key, str) or not PUBLIC_KEY_RE.fullmatch(public_key):
        raise PermissionDenied(UNAVAILABLE)
    native_sources.require_native()
    device = native_sources.current_device(user, public_key=public_key)
    community, _ = native_sources.community_for_relay(settings.COMMUNITY_CHAT_RELAY_URL)
    return community, canonical_hash([community, str(user.pk), str(device.pk), public_key, str(device.verified_at)])


@dataclass(frozen=True)
class Route:
    installation_id: str
    app_id: str
    label: str
    revision: str
    binding: object
    transport: object

    @property
    def direct(self):
        return self.transport is dot_matrix

    @property
    def inbox(self):
        return self.transport is private_inbox_transport

    @property
    def routine(self):
        return self.transport is grok_routine_transport


def _paired_inbox(binding):
    """A generated key alone does not prove the connector can answer a message."""
    issued = AgentAuditEvent.objects.filter(grant_id=binding.grant.pk,
        event_type="native.private_inbox.key_issued").order_by("-pk").values_list("created_at", flat=True).first()
    if not issued:
        return False
    # Rekey retires live requests but leaves older history in the same DM.
    # Qualify a fresh round-trip using only authenticated envelope metadata.
    return private_inbox_transport._timeline(binding).messages().filter(
        actor_kind="human", event_type="message.request", occurred_at__gte=issued, payload__state="replied").exists()


def _route(row, *, live):
    app = row.app_id
    if not enabled(app):
        return None
    if app != "openai-dot" and not native_providers.private_dm_available(app, row.owner_id, row.community_id):
        return None

    if private_inbox_link.serves(row):
        channel = private_inbox_link.payload_fields(row).get("native_dm_channel_id")
        revision = private_inbox_link.recipient_revision(row)
        if not channel or not revision:
            return None
        binding = private_inbox_link.binding(row, channel, relay=live)
        if not _paired_inbox(binding):
            return None
        transport = private_inbox_transport
    elif grok_routine_link.serves(row):
        channel = grok_routine_link.payload_fields(row).get("native_dm_channel_id")
        if not channel:
            return None
        binding = grok_routine_link._binding(row, channel, verify_relay=live)
        revision = binding.fingerprint()
        transport = grok_routine_transport
    else:
        if not enabled(app, direct=True):
            return None
        bridge_signin.require_connected(row)
        binding = dot_matrix.configured_binding(row)
        if not binding or binding.app_id != app:
            return None
        _, authority = dot_link.current(row)
        if live:
            # The operator-provisioned Dot path only checks its grant in
            # available_room. Require live community membership here too.
            if not binding.act_as:
                dot_link.require_membership(row)
            binding = dot_matrix.available_room(row, binding.channel)
        revision = canonical_hash([authority, binding.fingerprint()])
        transport = dot_matrix

    if str(UUID(binding.channel)) != binding.channel:
        return None
    # Keep installation names on the owner's UI only, with a stable suffix
    # for two bots named alike. Never interpolate a name into outbound text.
    alias = row.name.strip() if re.fullmatch(r"[a-zA-Z][a-zA-Z0-9 ]{0,29}", row.name or "") else ""
    parts = [PROVIDERS[app]]
    if alias and alias.casefold() != parts[0].casefold():
        parts.append(alias)
    parts.append(str(row.pk)[:8])
    digest = canonical_hash([str(row.pk), str(row.community_id), app, binding.channel, revision, transport.__name__])
    return Route(str(row.pk), app, " · ".join(parts), digest, binding, transport)


def choices(user, site, community, *, installation_id=None, live=False):
    """Discovery stays local. Dispatch verifies exactly one selected room and its current access."""
    if live and not installation_id:
        raise PermissionDenied(UNAVAILABLE)
    apps = [app for app in PROVIDERS if enabled(app)]
    if not apps:
        return []
    rows = AgentInstallation.objects.filter(
        Q(organization_id__isnull=True) | Q(organization_id=site.organization_id),
        owner=user, community_id=community, app_id__in=apps, state="active", is_active=True,
        suspended_at__isnull=True)
    if installation_id:
        rows = rows.filter(pk=installation_id)
    found = []
    for row in rows.select_related("owner", "owner_device").order_by("created_at", "pk")[:MAX_INSTALLATIONS]:
        try:
            route = _route(row, live=live)
        except (APIException, AgentPermissionDenied, AttributeError, KeyError, TypeError, ValueError, OSError):
            # A broken binding is unavailable. Never substitute another route.
            continue
        if route:
            found.append(route)
    return found


def local_delivery(route, transaction_id, text):
    """Look up a trigger that may have raced its receipt. Never read or return message bodies."""
    transport = route.transport
    timeline = transport._timeline(route.binding)
    source = timeline.transaction_key(text, transaction_id)
    digest = timeline._digest("text", timeline.resource + "\0" + text).hexdigest()
    request = timeline.messages().filter(source_event_id=source, actor_kind="human",
        event_type="message.request", payload_hash=digest).only("pk", "chain_id").annotate(
            transport_state=F("payload__state")).first()
    if not request:
        return None
    state = request.transport_state
    if state == "replied":
        # The transport records its reply and changes state under the
        # same request lock. Check the explicit actor and correlation too.
        if timeline.messages().filter(source_event_id="reply-" + source.removeprefix("out-"),
                actor_kind="agent", event_type="message.reply", chain_id=request.chain_id,
                payload__reply_to=timeline.receipt(request)["event_id"]).exists():
            return "replied"
        return None
    return {"rejected": "rejected", "accepted": "sent", "pending": "queued"}.get(state)


def explicit_reply(binding, event_id):
    """On owner refresh, count only direct text replies to this outbound Matrix event."""
    if not isinstance(event_id, str) or not dot_matrix.EVENT_ID.fullmatch(event_id):
        return False
    # Same strict correlation as reply_to_shared_request. A task, a poll,
    # an approval or a handoff is not an answer, even with a matching parent.
    events = binding.room_request("GET", "messages", params={"dir": "b", "limit": 50}).get("chunk")
    if not isinstance(events, list) or len(events) > 50:
        return False
    for event in events:
        if (not binding.accepts(event) or "state_key" in event
                or dot_timeline.PRESENTATION in event["content"]):
            continue
        unsigned = event.get("unsigned", {})
        if not isinstance(unsigned, dict) or "redacted_because" in unsigned:
            continue
        relations = unsigned.get("m.relations", {})
        if not isinstance(relations, dict) or "m.replace" in relations:
            continue
        if dot_matrix._shared_reply_body(binding, event_id, event) is not None:
            return True
    return False
