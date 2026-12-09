"""Owner-private display identity of the Dot in a verified bridge room."""

import base64
import hashlib
import time
import unicodedata
from urllib.parse import quote

from django.db import transaction
from rest_framework.exceptions import APIException, NotFound, ValidationError

from . import bridge_signin, dot_link, dot_matrix, native_installations, runtime
from .models import AgentAuditEvent, AgentInstallation

PREFERENCE_EVENT = "native.bridge.profile_preference"
PUBLIC_PICTURE_EVENT = "native.installation.picture"
NAME_SOURCES = {"provider", "installation"}
PICTURE_SOURCES = {"provider", "installation", "cleared"}


class ProfileChanged(APIException):
    status_code = 409
    default_detail = "This Dot profile changed. Refresh it before saving."


def _binding(installation):
    if not bridge_signin.enabled_for(installation):
        raise NotFound("This installation has no connected Dot profile.")
    grant, _ = dot_link.current(installation)
    record, state = bridge_signin.record(installation)
    if not record or not bridge_signin._valid(installation, record) or state != "connected":
        raise NotFound("Reconnect this Dot to view its profile.")
    return grant, record, bridge_signin.linked_binding(record)


def _preferences(installation, revision, provider_name_default):
    saved = AgentAuditEvent.objects.filter(grant__installation_id=installation.pk, event_type=PREFERENCE_EVENT,
                                           metadata__binding_revision=revision).order_by("-pk").first()
    public = AgentAuditEvent.objects.filter(grant__installation_id=installation.pk,
                                            event_type=PUBLIC_PICTURE_EVENT).order_by("-pk").first()
    picture_source = "installation" if native_installations.current_picture(installation) else "provider"
    if public and public.metadata.get("cleared") is True:
        picture_source = "cleared"
    return {
        "binding_revision": revision,
        "preference_revision": max(saved.pk if saved else 0, public.pk if public else 0),
        "name_source": saved.metadata["name_source"] if saved else ("provider" if provider_name_default else "installation"),
        "picture_source": saved.metadata["picture_source"] if saved else picture_source,
    }


def _provider_name(value):
    if not isinstance(value, str):
        return None
    return " ".join("".join(c for c in value if unicodedata.category(c) not in {"Cc", "Cf"}).split())[:120] or None


def _identity(binding, installation_id, with_picture):
    # The private homeserver holds the canonical identity. Cache bounded media briefly,
    # partitioned by verified room, owner and link, independently of timeline polling.
    key = f"dot-private-profile:v2:{installation_id}:{binding.fingerprint()}:{int(with_picture)}"
    cached = bridge_signin.cache.get(key)
    now = time.time()
    if cached and cached["refresh_at"] > now:
        return cached["name"], cached["picture"]
    try:
        status, profile = bridge_signin.matrix("GET", f"profile/{quote(binding.dot, safe='')}", binding.human, allow=(404,))
    except dot_matrix.BridgeUnavailable:
        # The caller has just reverified room membership and enrollment. A transient
        # profile read may reuse this binding's previous value for a bounded period.
        if cached:
            return cached["name"], cached["picture"]
        raise
    name = _provider_name(profile.get("displayname")) if status == 200 else None
    avatar = profile.get("avatar_url") if status == 200 and with_picture else None
    refresh_in = 300
    try:
        picture = bridge_signin.profile_picture(avatar, binding.human) if avatar else None
    except dot_matrix.BridgeUnavailable:
        if cached and cached["avatar"] == avatar:
            return name, cached["picture"]
        # This avatar has changed. Retry the image shortly and show the new name now.
        picture, refresh_in = None, 30
    bridge_signin.cache.set(key, {"name": name, "avatar": avatar, "picture": picture, "refresh_at": now + refresh_in},
                            timeout=24 * 60 * 60)
    return name, picture


def read(installation):
    """Resolve the bound Dot separately from the owner's public MLAI profile."""
    _, record, binding = _binding(installation)
    binding.verify_room()
    revision = binding.fingerprint()
    prefs = _preferences(installation, revision, record.get("provider_name_default", False))
    name, picture = _identity(binding, installation.pk, prefs["picture_source"] == "provider")
    # Recheck after I/O, including an unlink/relink by a different verified device.
    _, _, current = _binding(installation)
    if current.fingerprint() != revision:
        raise ProfileChanged()
    latest = _preferences(installation, revision, record.get("provider_name_default", False))
    if prefs != latest:
        raise ProfileChanged()
    image = None
    if picture:
        data, kind = picture
        image = {"type": kind, "data": base64.b64encode(data).decode("ascii"), "sha256": hashlib.sha256(data).hexdigest()}
    return {**prefs, "name": name if name and prefs["name_source"] == "provider" else installation.name,
            "provider_name": name, "picture": image}


def _require_revision(data, prefs):
    if (not isinstance(data, dict) or data.get("binding_revision") != prefs["binding_revision"]
            or type(data.get("preference_revision")) is not int
            or data["preference_revision"] != prefs["preference_revision"]):
        raise ProfileChanged()


@transaction.atomic
def choose(installation, data):
    """Store the owner's display preference while holding the installation write lock."""
    if (not isinstance(data, dict) or set(data) - {"binding_revision", "preference_revision", "name_source", "picture_source"}
            or not {"name_source", "picture_source"}.intersection(data)):
        raise ValidationError("Choose a Dot name or picture preference.")
    installation = runtime.locked(AgentInstallation.objects.all()).get(pk=installation.pk, owner_id=installation.owner_id)
    grant, record, binding = _binding(installation)
    binding.verify_room()
    prefs = _preferences(installation, binding.fingerprint(), record.get("provider_name_default", False))
    _require_revision(data, prefs)
    name, picture = data.get("name_source", prefs["name_source"]), data.get("picture_source", prefs["picture_source"])
    if not isinstance(name, str) or name not in NAME_SOURCES or not isinstance(picture, str) or picture not in PICTURE_SOURCES:
        raise ValidationError("Unknown Dot profile preference.")
    runtime.audit(PREFERENCE_EVENT, grant=grant, binding_revision=prefs["binding_revision"],
                  name_source=name, picture_source=picture)


def guard_public_picture(installation, expected):
    """Prevent an older client's automatic community upload from overriding a connected Dot."""
    if not bridge_signin.enabled_for(installation):
        if expected is not None:
            raise ProfileChanged()
        return
    link, state = bridge_signin.record(installation)
    if not link:
        if expected is not None:
            raise ProfileChanged()
        return
    if state != "connected" or not bridge_signin._valid(installation, link):
        raise ProfileChanged()
    prefs = _preferences(installation, bridge_signin.linked_binding(link).fingerprint(),
                         link.get("provider_name_default", False))
    _require_revision(expected, prefs)
