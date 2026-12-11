"""Bind an operator-provisioned Grok routine to its owner's signed private installation."""

import re
import secrets
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from . import bridge_signin, dot_link, dot_matrix, native_messaging, runtime
from .models import AgentGrant, AgentInstallation
from .policy import AgentPermissionDenied, canonical_hash

KEY = "grok_routine_link"
MODE = "grok_routine"
INSTRUCTIONS = ("Approve the routine in Grok to exchange new text messages with your bot. "
                "Messages you send here go to Grok, and its replies appear in this private DM.")
TTL = 900
UNAVAILABLE = "This Grok routine has not been configured for this installation."


def _config():
    value = getattr(settings, "AGENT_RUNTIME_GROK_ROUTINE_PILOT", {})
    return value if isinstance(value, dict) else {}


def available_for_owner(owner_id, community_id):
    """Only the named MLAI account and community may enroll the pilot."""
    config = _config()
    bot = config.get("bot_id")
    try:
        valid_community = str(UUID(config["community_id"])) == config["community_id"]
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    return bool(valid_community and re.fullmatch(r"[1-9][0-9]{0,17}", str(config.get("owner_id", "")))
                and getattr(settings, "AGENT_RUNTIME_ENABLED", False)
                and getattr(settings, "AGENT_RUNTIME_NATIVE_ENABLED", False)
                and community_id and str(community_id) == config.get("community_id")
                and str(owner_id) == str(config.get("owner_id", ""))
                and isinstance(bot, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,160}", bot))


def candidate_owner(owner_id):
    """Pre-filter the owner-scoped installation lookup; the result is checked against its community next."""
    return available_for_owner(owner_id, _config().get("community_id"))


def serves(installation):
    """Keep installations previously linked via a routine on that transport, including during outages."""
    return installation.app_id == "grok-bot" and (
        KEY in (getattr(installation, "native_cursor", None) or {})
        or (available_for_owner(installation.owner_id, getattr(installation, "community_id", None))
            and _config().get("installation_id") == str(installation.pk)))


def enrollment_cursor(app_id, owner_id, community_id):
    """Reserve a single routine installation while the enrollment holds the account lock."""
    if app_id != "grok-bot" or not available_for_owner(owner_id, community_id):
        return {}
    already_reserved = _config().get("installation_id") or AgentInstallation.objects.filter(
        owner_id=owner_id, community_id=community_id, app_id=app_id,
        is_active=True, native_cursor__has_key=KEY).exclude(state="revoked").exists()
    if already_reserved:
        if bridge_signin.enabled_for_owner(app_id, owner_id):
            return {}
        raise PermissionDenied("This Grok pilot has already reserved its installation.")
    return {KEY: {}}


def _ready_config():
    config = _config()
    url, host = config.get("webhook_url"), config.get("webhook_host")
    secret, token = config.get("webhook_secret"), config.get("reply_token")
    if (not isinstance(url, str) or not url.isascii() or not url.isprintable()
            or any(c.isspace() for c in url) or "\\" in url or "#" in url
            or not isinstance(host, str) or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", host)
            or not all(isinstance(s, str) and re.fullmatch(r"[!-~]{32,1024}", s) for s in (secret, token))
            or secrets.compare_digest(secret, token)):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc not in {host, host + ":443"} or parsed.path in {"", "/"}
                or str(UUID(config["installation_id"])) != config["installation_id"]):
            return None
    except (TypeError, AttributeError, KeyError, ValueError):
        return None
    return config if available_for_owner(config.get("owner_id"), config.get("community_id")) else None


def reply_token():
    """Return the callback credential only when the scoped pilot is configured."""
    config = _config()
    value = config.get("reply_token")
    if (candidate_owner(config.get("owner_id")) and isinstance(value, str)
            and re.fullmatch(r"[!-~]{32,1024}", value) and value != config.get("webhook_secret")):
        return value
    return ""


def _for_installation(row):
    config = _ready_config()
    if (config is None or row.app_id != "grok-bot" or config["installation_id"] != str(row.pk)
            or not available_for_owner(row.owner_id, row.community_id)):
        raise PermissionDenied(UNAVAILABLE)
    return config


def _context(row, *, check_membership=False):
    config = _for_installation(row)
    grant, context = dot_link.require_membership(row) if check_membership else dot_link.current(row)
    # Rotate the binding whenever a credential, provider destination, bot or signed grant changes.
    return grant, canonical_hash([context, config["bot_id"], config["webhook_url"],
                                  config["webhook_secret"], config["reply_token"]])


def _record(row):
    return (row.native_cursor or {}).get(KEY, {})


def _save(row, record):
    # Private-DM-only enrollments have no mention watch or polling cursor.
    row.native_cursor = {**(row.native_cursor or {}), KEY: record}
    row.save(update_fields=("native_cursor", "updated_at"))


def _state(row, context):
    record = _record(row)
    if record.get("channel") and record.get("context") == context:
        return {"linked": True, "state": "connected", "native_dm_channel_id": record["channel"]}
    if record.get("expires", 0) > timezone.now().timestamp() and record.get("context") == context:
        return {"linked": False, "state": "signing_in"}
    return {"linked": False, "state": "reconnect_required" if record.get("channel") else "none"}


def payload_fields(installation):
    """Return the existing native client contract without exposing routine credentials."""
    try:
        _, context = _context(installation)
    except (PermissionDenied, ValidationError, AgentPermissionDenied):
        return {}
    state = _state(installation, context)
    fields = {"native_link_available": True, "native_link_method": bridge_signin.METHOD,
              "native_link_state": state["state"]}
    if state["linked"]:
        fields["native_dm_channel_id"] = state["native_dm_channel_id"]
    return fields


def status(row, device_key):
    _, context = _context(row)
    return _state(row, context)


def _locked(row):
    return runtime.locked(AgentInstallation.objects.all()).get(pk=row.pk, owner_id=row.owner_id)


@transaction.atomic
def start(row, device_key):
    row = _locked(row)
    grant, context = _context(row)
    if bridge_signin.has_link_history(row):
        raise PermissionDenied("Use a separate installation for this Grok routine.")
    record = _record(row)
    state = _state(row, context)
    if state["linked"]:
        raise ValidationError("This Grok routine is already connected.")
    if state["state"] == "signing_in" and record.get("device") != device_key:
        raise PermissionDenied("Finish connecting on the device that started this request.")
    nonce = secrets.token_hex(32)
    _save(row, {"context": context, "nonce": canonical_hash(nonce), "device": device_key,
                "expires": int(timezone.now().timestamp()) + TTL})
    runtime.audit("native.grok_routine.link.started", grant=grant)
    return {"method": bridge_signin.METHOD, "expires_in": TTL, "step": {
        "type": "display_and_wait", "step_id": nonce, "display_and_wait": {"type": "nothing"},
        "instructions": "Connecting the Grok routine approved for your private conversation."}}


def _attempt(row, context, device_key, step_id):
    record = _record(row)
    if (record.get("context") != context or record.get("device") != device_key
            or record.get("expires", 0) <= timezone.now().timestamp()
            or not secrets.compare_digest(record.get("nonce", ""), canonical_hash(step_id))):
        raise PermissionDenied("This Grok connection attempt has expired or changed.")
    return record


def submit(row, data, device_key):
    if (not isinstance(data, dict) or set(data) != {"step_id"} or not isinstance(data["step_id"], str)
            or not re.fullmatch("[0-9a-f]{64}", data["step_id"])):
        raise ValidationError("Use the pending Grok connection step.")
    grant, context = _context(row)
    record = _attempt(row, context, device_key, data["step_id"])
    if record.get("channel"):
        return _state(row, context)
    channel = native_messaging.owner_dm_channel(row, grant)
    with transaction.atomic():
        row = _locked(row)
        grant, context = _context(row)
        record = _attempt(row, context, device_key, data["step_id"])
        if not record.get("channel"):
            _save(row, {**record, "channel": channel})
            runtime.audit("native.grok_routine.link.completed", grant=grant, channel=channel)
        return _state(row, context)


@transaction.atomic
def cancel(row, device_key):
    row = _locked(row)
    record = _record(row)
    if record and not record.get("channel"):
        if record.get("expires", 0) > timezone.now().timestamp() and record.get("device") != device_key:
            raise PermissionDenied("Cancel the request on the device that started it.")
        _save(row, {})
    return status(row, device_key) if record.get("channel") else {"linked": False, "state": "none"}


def disconnect(row):
    runtime.revoke_installation(row.pk, owner=row.owner)
    return {"linked": False, "state": "none"}


@dataclass(frozen=True)
class Binding:
    installation: AgentInstallation
    grant: AgentGrant
    channel: str
    revision: str
    bot_id: str
    webhook_url: str = field(repr=False)
    webhook_secret: str = field(repr=False)
    reply_token: str = field(repr=False)

    def fingerprint(self):
        return self.revision


def _binding(installation, channel, *, verify_relay):
    grant, context = _context(installation, check_membership=verify_relay)
    record = _record(installation)
    if not channel or record.get("channel") != str(channel) or record.get("context") != context:
        raise NotFound("This private conversation is unavailable.")
    if verify_relay and native_messaging.owner_dm_channel(installation, grant) != record["channel"]:
        raise PermissionDenied("The private conversation has changed.")
    config = _for_installation(installation)
    revision = canonical_hash([context, str(channel), record["nonce"]])
    return Binding(installation, grant, str(channel), revision, config["bot_id"], config["webhook_url"],
                   config["webhook_secret"], config["reply_token"])


def binding(installation, channel):
    """Verify current owner authority, relay membership and the linked DM for each chat operation."""
    return _binding(installation, channel, verify_relay=True)


def require_current(previous):
    """Recheck local authority under an installation lock in the caller's send or reply transaction."""
    current = _binding(_locked(previous.installation), previous.channel, verify_relay=False)
    dot_matrix.require_revision(current, previous.revision)
    return current


def callback_binding():
    """Resolve the callback from trusted configuration, ignoring any destination supplied by Grok."""
    config = _ready_config()
    if config is None:
        return None
    rows = AgentInstallation.objects.select_related("owner", "owner_device")
    row = rows.filter(
        pk=config["installation_id"], app_id="grok-bot", owner_id=config["owner_id"],
        community_id=config["community_id"], state="active", is_active=True).first()
    if row is None or not _record(row).get("channel"):
        return None
    return require_current(binding(row, _record(row)["channel"]))
