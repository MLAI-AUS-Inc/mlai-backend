"""Owner enrollment for a qualified native Dot authorization broker.

MLAI stores an expiring nonce digest and binding receipts. Provider and Matrix
credentials never enter the browser API. A broker heartbeat is scoped to the
current installation and its signed enrollment grant.
"""

import hashlib
import re
import secrets
from dataclasses import replace
from datetime import timedelta
from math import ceil
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core.cache import caches
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from . import dot_matrix, native_installations, native_sources, runtime
from .models import AgentAuditEvent
from .policy import AgentPermissionDenied, canonical_hash, validate_grant_base

cache = caches["dot_link"]
TTL = 900
HEARTBEAT_TTL = 90
STATE = re.compile(r"^[A-Za-z0-9_-]{43}$")
SHA256 = re.compile(r"^[a-f0-9]{64}$")
ISSUED = "native.dot.link.started"
LINKED = "native.dot.link.completed"
AUTH_METHOD = "native-provider-redirect-v1"


def pilot(installation):
    from . import bridge_signin
    return (installation.app_id == "openai-dot" and str(installation.pk) in settings.AGENT_RUNTIME_DOT_LINK_INSTALLATIONS
            and not bridge_signin.has_link_history(installation))


def checked_url(raw, *, origin=False):
    try:
        parsed = urlsplit(raw)
        if (not raw or not raw.isascii() or not raw.isprintable() or any(c.isspace() for c in raw)
                or "\\" in raw or parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.port == 0 or "?" in raw or "#" in raw
                or (origin and parsed.path not in {"", "/"})):
            return None
        return raw.rstrip("/") if origin else raw
    except (AttributeError, TypeError, ValueError):
        return None


def configured():
    return bool(checked_url(settings.AGENT_RUNTIME_DOT_LINK_BROKER_URL)
                and checked_url(settings.AGENT_RUNTIME_ISSUER, origin=True)
                and len(settings.AGENT_RUNTIME_DOT_LINK_SERVICE_KEY) >= 32
                and checked_url(settings.AGENT_RUNTIME_DOT_MATRIX_ORIGIN, origin=True)
                and Path(settings.AGENT_RUNTIME_DOT_MATRIX_BINDINGS_FILE).is_file()
                and (not settings.AGENT_RUNTIME_DOT_MATRIX_CA_FILE
                     or Path(settings.AGENT_RUNTIME_DOT_MATRIX_CA_FILE).is_file()))


def authority(installation, grant, *, now=None):
    """The owner proof and resource belong to this installation and community."""
    native_sources.require_native()
    from . import native_providers
    private_dm = native_providers.private_dm_available(installation.app_id, installation.owner_id, installation.community_id)
    if ((installation.app_id != "openai-dot" and not private_dm) or grant is None or not installation.owner_device_id
            or not installation.public_key or not installation.owner_attestation):
        raise PermissionDenied("Finish proving ownership of this Dot.")
    validate_grant_base(grant, now=now)
    community, _ = native_sources.community_config(installation.community_id)
    scopes = {native_providers.PRIVATE_DM_SCOPE} if private_dm else set(native_installations.DOT_SCOPES)
    if (grant.installation_id != installation.pk or set(grant.scopes) != scopes
            or len(grant.resources) != 1 or native_sources.parse_resource(grant.resources[0])[0] != community):
        raise PermissionDenied("The Dot enrollment has changed.")
    device = native_sources.current_device(installation.owner, public_key=installation.owner_device.public_key)
    if device.pk != installation.owner_device_id:
        raise PermissionDenied("The enrolling device is no longer verified.")
    return canonical_hash(([installation.app_id] if private_dm else []) + [str(installation.pk), str(installation.owner_id), str(installation.organization_id),
        community, str(device.pk), device.public_key, installation.public_key, str(grant.pk), grant.generation,
        grant.resources[0], installation.owner_attestation])


def current(installation):
    grant = native_installations.latest_grant(installation)
    return grant, authority(installation, grant)


def require_membership(installation):
    """Check the signed grant and the enrolling device's current access to its relay resource."""
    grant, context = current(installation)
    if not native_installations.sources_available(
            installation.owner, grant.resources[0], installation.owner_device.public_key):
        raise PermissionDenied("You no longer have access to this agent's registration channel.")
    return grant, context


def heartbeat_key(context):
    return "native-dot-link-ready:" + canonical_hash([context, settings.AGENT_RUNTIME_DOT_LINK_BROKER_URL])


def publish_readiness(installation, data):
    if not pilot(installation) or not configured():
        raise NotFound()
    if (not isinstance(data, dict) or set(data) != {"method", "ready", "pairing"} or data["method"] != AUTH_METHOD
            or type(data["ready"]) is not bool or not isinstance(data["pairing"], str) or not SHA256.fullmatch(data["pairing"])):
        raise ValidationError("Report the native Dot provider authorization capability.")
    _, context = current(installation)
    if data["ready"]:
        cache.set(heartbeat_key(context), data["pairing"], HEARTBEAT_TTL)
    else:
        cache.delete(heartbeat_key(context))
    return {"expires_in": HEARTBEAT_TTL if data["ready"] else 0}


def ready_pairing(context):
    if not configured():
        return None
    try:
        pairing = cache.get(heartbeat_key(context))
        return pairing if isinstance(pairing, str) and SHA256.fullmatch(pairing) else None
    except Exception:
        # Shared readiness storage can be unavailable during a failover.
        return None


def link_fields(installation, grant, *, now):
    if not pilot(installation):
        return {}
    try:
        context = authority(installation, grant, now=now)
    except (AgentPermissionDenied, PermissionDenied, ValidationError):
        return {"native_link_available": False}
    return {"native_link_available": ready_pairing(context) is not None}


def digest(state):
    if not isinstance(state, str) or not STATE.fullmatch(state):
        raise PermissionDenied("This Dot sign-in has expired or changed.")
    return hashlib.sha256(state.encode("ascii")).hexdigest()


def pending(grant, context, state, *, now):
    latest = AgentAuditEvent.objects.filter(grant=grant, event_type=ISSUED).order_by("-pk").first()
    if (latest is None or latest.created_at + timedelta(seconds=TTL) <= now
            or latest.metadata.get("context") != context
            or not secrets.compare_digest(latest.metadata.get("nonce", ""), digest(state))):
        raise PermissionDenied("This Dot sign-in has expired or changed.")
    return latest


def require_ready(installation):
    if not pilot(installation):
        raise NotFound()
    grant, context = current(installation)
    pairing = ready_pairing(context)
    if pairing is None:
        raise dot_matrix.BridgeUnavailable("ChatGPT sign-in is currently unavailable for this connection.")
    return grant, context, pairing


def completion_id(grant, context):
    return AgentAuditEvent.objects.filter(
        grant=grant, event_type=LINKED, metadata__context=context,
    ).order_by("-pk").values_list("pk", flat=True).first()


def lock_current_grant(grant, context):
    locked = runtime._grant(grant.pk)
    latest = native_installations.latest_grant(locked.installation)
    if latest is None or latest.pk != locked.pk or authority(locked.installation, locked) != context:
        raise PermissionDenied("The Dot enrollment changed during sign-in.")
    return locked


def start(installation):
    grant, context, pairing = require_ready(installation)
    previous_completion = completion_id(grant, context)
    if dot_matrix.configured_binding(installation):
        raise ValidationError("This Dot already has a native conversation.")
    state = secrets.token_urlsafe(32)
    with transaction.atomic():
        locked = lock_current_grant(grant, context)
        if completion_id(locked, context) != previous_completion:
            raise PermissionDenied("The Dot connection changed. Refresh before starting sign-in again.")
        runtime.audit(ISSUED, grant=locked, context=context, nonce=digest(state), pairing=pairing,
                      broker=canonical_hash(settings.AGENT_RUNTIME_DOT_LINK_BROKER_URL))
    path = reverse("native-dot-link-authorize", kwargs={"installation_id": installation.pk})
    return {"url": checked_url(settings.AGENT_RUNTIME_ISSUER, origin=True) + path + "?" + urlencode({"state": state}),
            "expires_in": TTL}


def redirect_url(installation, state):
    digest(state)
    grant, context, pairing = require_ready(installation)
    issued = pending(grant, context, state, now=timezone.now())
    if (issued.metadata.get("pairing") != pairing
            or issued.metadata.get("broker") != canonical_hash(settings.AGENT_RUNTIME_DOT_LINK_BROKER_URL)):
        raise PermissionDenied("The provider sign-in target has changed.")
    if AgentAuditEvent.objects.filter(grant=grant, event_type=LINKED, metadata__request=issued.pk).exists():
        raise PermissionDenied("This Dot sign-in has already finished.")
    return settings.AGENT_RUNTIME_DOT_LINK_BROKER_URL + "?" + urlencode({
        "installation_id": str(installation.pk), "state": state})


def confirmed_binding(installation, binding, state_digest):
    """Expose only activity since the owner completed this link, including on reconnect."""
    if not pilot(installation):
        return None
    try:
        grant, context = current(installation)
    except (AgentPermissionDenied, PermissionDenied, ValidationError):
        return None
    latest = AgentAuditEvent.objects.filter(
        grant=grant, event_type__in=(ISSUED, LINKED), metadata__context=context,
    ).order_by("-pk").first()
    if (latest is None or latest.event_type != LINKED or latest.metadata.get("nonce") != state_digest
            or latest.metadata.get("binding") != binding.fingerprint()):
        return None
    linked_at_ms = ceil(latest.created_at.timestamp() * 1000)
    return replace(binding, since_ms=max(binding.since_ms, linked_at_ms))


def complete(installation, data):
    if not pilot(installation) or not configured():
        raise NotFound()
    if (not isinstance(data, dict) or set(data) != {"state", "binding", "pairing"}
            or not all(isinstance(data[key], str) and SHA256.fullmatch(data[key]) for key in ("binding", "pairing"))):
        raise ValidationError("Provide the handoff state and verified room fingerprint.")
    nonce = digest(data["state"])
    grant, context = current(installation)
    issued = pending(grant, context, data["state"], now=timezone.now())
    if (issued.metadata.get("pairing") != data["pairing"]
            or issued.metadata.get("broker") != canonical_hash(settings.AGENT_RUNTIME_DOT_LINK_BROKER_URL)):
        raise PermissionDenied("The provider account or Dot does not match this sign-in.")
    candidate, declared = dot_matrix.provisioned_binding(installation)
    if (candidate is None or declared != nonce or candidate.fingerprint() != data["binding"]):
        raise PermissionDenied("The provider room does not match this sign-in.")
    # Matrix round trips must finish before a DB lock is acquired.
    candidate.verify_room()
    with transaction.atomic():
        locked = lock_current_grant(grant, context)
        issued = pending(locked, context, data["state"], now=timezone.now())
        previous = AgentAuditEvent.objects.filter(grant=locked, event_type=LINKED, metadata__request=issued.pk).first()
        if previous:
            if previous.metadata.get("binding") != data["binding"]:
                raise PermissionDenied("This sign-in was used for another room.")
        else:
            runtime.audit(LINKED, grant=locked, request=issued.pk, context=context,
                          nonce=nonce, binding=candidate.fingerprint())
    return {"linked": True}
