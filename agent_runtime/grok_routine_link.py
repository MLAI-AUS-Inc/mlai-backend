"""Bind an operator-provisioned Grok routine to its owner's signed private installation."""

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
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


def _entries():
    """Accept the original single-owner object and a hosted registry of independent owners."""
    if not (settings.AGENT_RUNTIME_ENABLED and settings.AGENT_RUNTIME_NATIVE_ENABLED):
        return ()
    path = getattr(settings, "AGENT_RUNTIME_GROK_ROUTINE_FILE", "")
    if path:
        try:
            with Path(path).open("rb") as registry:
                payload = registry.read(256 * 1024 + 1)
            if len(payload) > 256 * 1024:
                return ()
            value = json.loads(payload)
        except (OSError, ValueError, RecursionError):
            return ()
    else:
        value = getattr(settings, "AGENT_RUNTIME_GROK_ROUTINE_PILOT", {})
    entries = [value] if isinstance(value, dict) else value
    if not isinstance(entries, list) or len(entries) > 100:
        return ()
    members, bots, credentials, hooks, installations = set(), set(), set(), set(), set()
    for config in entries:
        if not isinstance(config, dict):
            return ()
        owner, community = str(config.get("owner_id", "")), config.get("community_id")
        bot = config.get("bot_id")
        try:
            if not isinstance(community, str) or str(UUID(community)) != community:
                return ()
        except ValueError:
            return ()
        if (not re.fullmatch(r"[1-9][0-9]{0,17}", owner) or not isinstance(bot, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", bot)
                or (owner, community) in members or bot in bots):
            return ()
        members.add((owner, community))
        bots.add(bot)
        # Refuse ambiguous routes and credentials, including a webhook key used as another bot's bearer.
        for key, seen in (("reply_token", credentials), ("webhook_secret", credentials),
                          ("webhook_url", hooks), ("installation_id", installations)):
            if key in config:
                item = config[key]
                if not isinstance(item, str) or not item:
                    if path:
                        continue  # _ready_config excludes incomplete hosted entries below.
                    return ()
                if item in seen:
                    return ()
                seen.add(item)
    if path:
        return [config for config in entries if _ready_config(config)]
    return entries


def configured():
    """Wake the native provisioner for routine pilots independently of Matrix sign-in."""
    return bool(_entries())


def _config(owner_id, community_id):
    return next((entry for entry in _entries() if str(entry["owner_id"]) == str(owner_id)
                 and entry["community_id"] == str(community_id)), {})


def available_for_owner(owner_id, community_id):
    """Check the member and community together before offering enrollment."""
    return bool(_config(owner_id, community_id))


def candidate_owner(owner_id):
    """The following installation lookup also checks the community."""
    return any(str(entry["owner_id"]) == str(owner_id) for entry in _entries())


def serves(installation):
    """Keep installations previously linked via a routine on that transport, including during outages."""
    return installation.app_id == "grok-bot" and (
        KEY in (getattr(installation, "native_cursor", None) or {})
        or (available_for_owner(installation.owner_id, getattr(installation, "community_id", None))
            and _config(installation.owner_id, installation.community_id).get("installation_id") == str(installation.pk)))


def enrollment_cursor(app_id, owner_id, community_id):
    """Reserve a single routine installation while the enrollment holds the account lock."""
    if app_id != "grok-bot" or not available_for_owner(owner_id, community_id):
        return {}
    already_reserved = _config(owner_id, community_id).get("installation_id") or AgentInstallation.objects.filter(
        owner_id=owner_id, community_id=community_id, app_id=app_id,
        is_active=True, native_cursor__has_key=KEY).exclude(state="revoked").exists()
    if already_reserved:
        if bridge_signin.enabled_for_owner(app_id, owner_id):
            return {}
        raise PermissionDenied("This Grok pilot has already reserved its installation.")
    return {KEY: {}}


def _ready_config(config):
    url, host = config.get("webhook_url"), config.get("webhook_host")
    secret, token = config.get("webhook_secret"), config.get("reply_token")
    if (not isinstance(url, str) or not url.isascii() or not url.isprintable()
            or any(c.isspace() for c in url) or "\\" in url or "#" in url
            or not isinstance(host, str) or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", host)
            or not all(isinstance(s, str) and re.fullmatch(r"[!-~]{32,1024}", s) for s in (secret, token))
            or secrets.compare_digest(secret, token)):
        return None
    # Standalone pilots historically require an operator to confirm the installation ID.
    # A hosted registry can instead admit the unique installation reserved by signed enrollment.
    hosted = bool(getattr(settings, "AGENT_RUNTIME_GROK_ROUTINE_FILE", ""))
    if not config.get("installation_id") and not hosted:
        return None
    if hosted and (host != "api2.cursor.sh" or not re.fullmatch(
            r"https://api2\.cursor\.sh/automations/webhook/[A-Za-z0-9_-]+", url)):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc not in {host, host + ":443"} or parsed.path in {"", "/"}
                or ("installation_id" in config and str(UUID(config["installation_id"])) != config["installation_id"])):
            return None
    except (TypeError, AttributeError, KeyError, ValueError):
        return None
    return config


def connector_scope(credential):
    """Resolve a secret bearer to a non-secret member/community identity before processing MCP."""
    matched = None
    for config in _entries():
        token = config.get("reply_token")
        if (isinstance(token, str) and re.fullmatch(r"[!-~]{32,1024}", token)
                and secrets.compare_digest(credential, token.encode("ascii"))):
            matched = (str(config["owner_id"]), config["community_id"], hashlib.sha256(credential).digest())
    return matched


def _for_installation(row):
    config = _ready_config(_config(row.owner_id, row.community_id))
    if config is None or row.app_id != "grok-bot":
        raise PermissionDenied(UNAVAILABLE)
    pinned = config.get("installation_id")
    if (pinned and pinned != str(row.pk)) or (not pinned and KEY not in (row.native_cursor or {})):
        raise PermissionDenied(UNAVAILABLE)
    return config


def _context(row, *, check_membership=False):
    config = _for_installation(row)
    grant, context = dot_link.require_membership(row) if check_membership else dot_link.current(row)
    # The credentials used for delivery must come from the same registry read as this digest.
    digest = canonical_hash([context, config["bot_id"], config["webhook_url"],
                             config["webhook_secret"], config["reply_token"]])
    return grant, digest, config


def _record(row):
    return (row.native_cursor or {}).get(KEY, {})


def draft_revision(row):
    """Return the current linked DM fingerprint after the caller validated its context."""
    record = _record(row)
    if not record.get("channel") or not record.get("nonce") or not record.get("context"):
        return None
    return canonical_hash([record["context"], record["channel"], record["nonce"]])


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
        _, context, _ = _context(installation)
    except (PermissionDenied, ValidationError, AgentPermissionDenied):
        return {}
    state = _state(installation, context)
    fields = {"native_link_available": True, "native_link_method": bridge_signin.METHOD,
              "native_link_state": state["state"]}
    if state["linked"]:
        fields["native_dm_channel_id"] = state["native_dm_channel_id"]
    return fields


def status(row, device_key):
    _, context, _ = _context(row)
    return _state(row, context)


def _locked(row):
    return runtime.locked(AgentInstallation.objects.all()).get(pk=row.pk, owner_id=row.owner_id)


@transaction.atomic
def start(row, device_key):
    row = _locked(row)
    grant, context, _ = _context(row)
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
    grant, context, _ = _context(row)
    record = _attempt(row, context, device_key, data["step_id"])
    if record.get("channel"):
        return _state(row, context)
    channel = native_messaging.owner_dm_channel(row, grant)
    with transaction.atomic():
        row = _locked(row)
        grant, context, _ = _context(row)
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
    grant, context, config = _context(installation, check_membership=verify_relay)
    record = _record(installation)
    if not channel or record.get("channel") != str(channel) or record.get("context") != context:
        raise NotFound("This private conversation is unavailable.")
    if verify_relay and native_messaging.owner_dm_channel(installation, grant) != record["channel"]:
        raise PermissionDenied("The private conversation has changed.")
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


def callback_binding(scope):
    """Only the installation authorized by this connector may receive the callback."""
    owner, community, credential_digest = scope
    config = _ready_config(_config(owner, community))
    if config is None or not secrets.compare_digest(
            hashlib.sha256(config["reply_token"].encode("ascii")).digest(), credential_digest):
        return None
    rows = AgentInstallation.objects.select_related("owner", "owner_device").filter(
        app_id="grok-bot", owner_id=config["owner_id"], community_id=config["community_id"],
        state="active", is_active=True)
    if config.get("installation_id"):
        rows = rows.filter(pk=config["installation_id"])
    else:
        rows = rows.filter(native_cursor__has_key=KEY)
    matches = list(rows[:2])
    if len(matches) != 1 or not _record(matches[0]).get("channel"):
        return None
    row = matches[0]
    current = require_current(binding(row, _record(row)["channel"]))
    if not secrets.compare_digest(current.reply_token, config["reply_token"]):
        return None
    return current
