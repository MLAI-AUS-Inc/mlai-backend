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
    default_detail = "This agent profile changed. Refresh it before saving."


def _adapter(installation):
    from . import grok_routine_link, private_inbox_link
    for link in (private_inbox_link, grok_routine_link):
        if link.KEY in (getattr(installation, "native_cursor", None) or {}) and link.serves(installation):
            return link
    return None


def _profile_revision(binding):
    """Re-pairing an inbox changes picture authority even if the DM is retained."""
    from . import private_inbox_link
    if isinstance(binding, private_inbox_link.Binding):
        return private_inbox_link.recipient_revision(binding.installation)
    return binding.fingerprint()


def _private_key(binding):
    row = binding.installation
    record = _adapter(row)._record(row)
    # Rotating a paired connector key preserves the DM but retires its image.
    stamp = hashlib.sha256(str(record.get("digest", "")).encode()).hexdigest()
    return f"agent-picture:{row.owner_id}:{row.pk}:{binding.fingerprint()}:{stamp}"


def receive_picture(binding, meta):
    """Accept an optional agent portrait only after an authenticated, correlated reply."""
    if not binding or not isinstance(meta, dict) or "mlai/agentPicture" not in meta:
        return
    value = meta["mlai/agentPicture"]
    try:
        if value is None:
            bridge_signin.cache.delete(_private_key(binding))
            return
        if not isinstance(value, str) or not 0 < len(value) <= 32768:
            return
        data = base64.b64decode(value, validate=True)
        kind = bridge_signin.picture_type(data)
        if kind in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
            from io import BytesIO
            from PIL import Image
            with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF")) as image:
                if max(image.size) > 1024 or getattr(image, "n_frames", 1) > 1:
                    return
                image.verify()
            bridge_signin.cache.set(_private_key(binding), (data, kind), timeout=86400)
    except Exception:
        # A malformed attachment or cache outage cannot invalidate a saved reply.
        return


def _binding(installation):
    link = _adapter(installation)
    if link:
        record = link._record(installation)
        if not link.draft_revision(installation):
            raise NotFound("Reconnect this private agent to view its profile.")
        binding = link.binding(installation, record.get("channel"))
        return binding.grant, record, binding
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
    if saved and (not public or public.pk < saved.pk):
        picture_source = saved.metadata["picture_source"]
    return {
        "binding_revision": revision,
        "preference_revision": max(saved.pk if saved else 0, public.pk if public else 0),
        "name_source": saved.metadata["name_source"] if saved else ("provider" if provider_name_default else "installation"),
        "picture_source": picture_source,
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
    if not _adapter(installation):
        binding.verify_room()
    revision = _profile_revision(binding)
    prefs = _preferences(installation, revision, record.get("provider_name_default", False))
    private = _adapter(installation)
    if private:
        name, picture = None, bridge_signin.cache.get(_private_key(binding))
    else:
        name, picture = _identity(binding, installation.pk, prefs["picture_source"] == "provider")
    # Recheck after I/O, including an unlink/relink by a different verified device.
    if private:
        installation = AgentInstallation.objects.get(pk=installation.pk, owner_id=installation.owner_id)
    _, _, current = _binding(installation)
    if private and (not _adapter(installation) or _private_key(binding) != _private_key(current)):
        raise ProfileChanged()
    if _profile_revision(current) != revision:
        raise ProfileChanged()
    latest = _preferences(installation, revision, record.get("provider_name_default", False))
    if prefs != latest:
        raise ProfileChanged()
    image = None
    if picture and prefs["picture_source"] == "provider":
        data, kind = picture
        image = {"type": kind, "data": base64.b64encode(data).decode("ascii"), "sha256": hashlib.sha256(data).hexdigest()}
    return {**prefs, "name": name if name and prefs["name_source"] == "provider" else installation.name,
            "provider_name": name, "picture": image,
            **({"provider_picture_available": bool(picture)} if private else {})}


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
        raise ValidationError("Choose an agent name or picture preference.")
    installation = runtime.locked(AgentInstallation.objects.all()).get(pk=installation.pk, owner_id=installation.owner_id)
    grant, record, binding = _binding(installation)
    if not _adapter(installation):
        binding.verify_room()
    prefs = _preferences(installation, _profile_revision(binding), record.get("provider_name_default", False))
    _require_revision(data, prefs)
    name, picture = data.get("name_source", prefs["name_source"]), data.get("picture_source", prefs["picture_source"])
    if not isinstance(name, str) or name not in NAME_SOURCES or not isinstance(picture, str) or picture not in PICTURE_SOURCES:
        raise ValidationError("Unknown agent profile preference.")
    runtime.audit(PREFERENCE_EVENT, grant=grant, binding_revision=prefs["binding_revision"],
                  name_source=name, picture_source=picture)


def guard_public_picture(installation, expected):
    """Prevent an older client's automatic community upload from overriding a connected Dot."""
    link = _adapter(installation)
    if link and link.draft_revision(installation):
        _, _, binding = _binding(installation)
        _require_revision(expected, _preferences(installation, _profile_revision(binding), False))
        return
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
