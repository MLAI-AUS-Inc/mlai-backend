"""Member-approved text inboxes for personal Muse and Claude connectors."""

from dataclasses import dataclass
import json
from pathlib import Path
import re
import secrets
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from . import bridge_signin, dot_link, dot_matrix, native_messaging, runtime
from .models import AgentGrant, AgentInstallation
from .policy import AgentPermissionDenied, canonical_hash

MODE = KEY = "private_inbox"
PROVIDERS = {"meta-muse": "mlai_muse_", "claude-duet": "mlai_duet_"}
TTL = 900
INSTRUCTIONS = ("Pair your personal connector in Apps & agents. It checks new text on request or on a "
                "schedule and may ask you to approve replies. Messages wait up to 24 hours.")
UNAVAILABLE = "This private inbox is unavailable."


class ExistingKey(APIException):
    status_code = 409
    default_detail = "A key already exists. Choose Replace key to disconnect the previous connector."


def _registry():
    """An explicit operator invitation only enables enrollment. It grants no message access."""
    path = getattr(settings, "AGENT_RUNTIME_PRIVATE_INBOX_FILE", "")
    if not (path and settings.AGENT_RUNTIME_ENABLED and settings.AGENT_RUNTIME_NATIVE_ENABLED):
        return {}
    try:
        with Path(path).open("rb") as source:
            data = source.read(65537)
        if len(data) > 65536:
            return {}
        entries = json.loads(data)
        if not isinstance(entries, list) or len(entries) > 100:
            return {}
        result = {}
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"owner_id", "community_id", "providers"}:
                return {}
            owner, community, providers = str(entry["owner_id"]), entry["community_id"], entry["providers"]
            if (not re.fullmatch("[1-9][0-9]{0,17}", owner) or not isinstance(community, str)
                    or str(UUID(community)) != community or (owner, community) in result
                    or not isinstance(providers, list) or not providers or not set(providers) <= PROVIDERS.keys()
                    or len(set(providers)) != len(providers)):
                return {}
            result[owner, community] = frozenset(providers)
        return result
    except (OSError, ValueError, TypeError, RecursionError):
        return {}


def open_providers():
    """Providers every signed-in member may enroll, when the member rollout switch is on.

    Enrollment still requires a verified device and a signed owner proof, and each
    access rechecks live membership of the community's relay.
    """
    if not (getattr(settings, "AGENT_RUNTIME_PRIVATE_INBOX_ALL_MEMBERS_ENABLED", False)
            and settings.AGENT_RUNTIME_ENABLED and settings.AGENT_RUNTIME_NATIVE_ENABLED):
        return frozenset()
    return frozenset(getattr(settings, "AGENT_RUNTIME_PRIVATE_INBOX_ALL_MEMBERS_PROVIDERS", ())) & PROVIDERS.keys()


def _open_to(owner, community):
    """Admit any real account in a community configured for native agents."""
    owner = str(owner)
    if not re.fullmatch("[1-9][0-9]{0,17}", owner) or str(community) not in map(
            str, getattr(settings, "AGENT_RUNTIME_NATIVE_COMMUNITIES", {})):
        return frozenset()
    return open_providers()


def invitations(owner, community):
    return _registry().get((str(owner), str(community)), frozenset()) | _open_to(owner, community)


def configured(app_id):
    return app_id in PROVIDERS and (app_id in open_providers()
                                    or any(app_id in scopes for scopes in _registry().values()))


def candidate_providers(owner):
    """Narrow the owner lookup before the installation's exact community is known."""
    invited = {provider for (member, _), providers in _registry().items() if member == str(owner)
               for provider in providers}
    return invited | (open_providers() if re.fullmatch("[1-9][0-9]{0,17}", str(owner)) else set())


def available(app_id, owner, community):
    return app_id in PROVIDERS and app_id in invitations(owner, community)


def serves(row):
    return row.app_id in PROVIDERS and KEY in (getattr(row, "native_cursor", None) or {})


def enrollment_cursor(app_id, owner, community):
    if not available(app_id, owner, community):
        return {}
    from .native_installations import lapsed
    rows = AgentInstallation.objects.filter(owner_id=owner, community_id=community, app_id=app_id,
            is_active=True, native_cursor__has_key=KEY).exclude(state="revoked")
    if any(not lapsed(row, now=timezone.now()) for row in rows):
        raise PermissionDenied("Use the existing installation for this private inbox.")
    return {KEY: {}}


def _record(row):
    return (row.native_cursor or {}).get(KEY, {})


def draft_revision(row):
    """Return the current linked DM fingerprint after the caller validated its context."""
    record = _record(row)
    if not record.get("channel") or not record.get("nonce") or not record.get("context") or not record.get("digest"):
        return None
    return canonical_hash([record["context"], record["channel"], record["nonce"]])


def recipient_revision(row):
    """Pin Pulse delivery to the current paired connector as well as the DM."""
    revision = draft_revision(row)
    return canonical_hash([revision, _record(row)["digest"]]) if revision else None


def _save(row, record):
    row.native_cursor = {**(row.native_cursor or {}), KEY: record}
    row.save(update_fields=("native_cursor", "updated_at"))


def _lock(row):
    return runtime.locked(AgentInstallation.objects.all()).get(pk=row.pk, owner_id=row.owner_id)


def _context(row, *, relay=False):
    if (not serves(row) or not available(row.app_id, row.owner_id, row.community_id)
            or not row.is_active or row.state != "active"):
        raise PermissionDenied(UNAVAILABLE)
    # Validate the live attestation on every access. A routine 30-day renewal
    # changes its signature, but the same owner, device and grant keep their DM.
    grant, _ = dot_link.require_membership(row) if relay else dot_link.current(row)
    return grant, canonical_hash([MODE, row.app_id, str(row.pk), str(row.owner_id),
        str(row.organization_id), str(row.community_id), str(row.owner_device_id),
        row.owner_device.public_key, row.public_key, str(grant.pk), grant.generation, grant.resources])


def status(row, device_key):
    _, context = _context(row)
    record = _record(row)
    if record.get("context") != context:
        return {"linked": False, "state": "reconnect_required" if record.get("channel") else "none"}
    if record.get("channel"):
        return {"linked": True, "state": "connected", "native_dm_channel_id": record["channel"]}
    pending = record.get("expires", 0) > timezone.now().timestamp()
    return {"linked": False, "state": "signing_in" if pending else "none"}


def payload_fields(row):
    try:
        state = status(row, None)
    except (PermissionDenied, ValidationError, AgentPermissionDenied):
        return {}
    return {"native_link_available": True, "native_link_method": bridge_signin.METHOD,
            "native_link_state": state["state"], "native_inbox_paired": bool(state["linked"] and _record(row).get("digest")),
            **({"native_dm_channel_id": state["native_dm_channel_id"]} if state["linked"] else {})}


@transaction.atomic
def start(row, device_key):
    row = _lock(row)
    grant, context = _context(row)
    record = _record(row)
    if bridge_signin.has_link_history(row) or (record.get("channel") and record.get("context") == context):
        raise PermissionDenied("Use the existing connection.")
    if record.get("expires", 0) > timezone.now().timestamp() and record.get("device") != device_key:
        raise PermissionDenied("Finish connecting on the original device.")
    nonce = secrets.token_hex(32)
    _save(row, {"device": device_key, "context": context, "nonce": canonical_hash(nonce),
                "expires": int(timezone.now().timestamp()) + TTL})
    runtime.audit("native.private_inbox.started", grant=grant)
    return {"method": bridge_signin.METHOD, "expires_in": TTL, "step": {
        "type": "display_and_wait", "step_id": nonce, "display_and_wait": {"type": "nothing"},
        "instructions": "Opening a private conversation for your connector."}}


def _attempt(row, device_key, nonce):
    grant, context = _context(row)
    record = _record(row)
    if (record.get("device") != device_key or record.get("context") != context
            or record.get("expires", 0) <= timezone.now().timestamp()
            or not secrets.compare_digest(record.get("nonce", ""), canonical_hash(nonce))):
        raise PermissionDenied("This connection has expired or changed.")
    return grant, record


def submit(row, data, device_key):
    if (not isinstance(data, dict) or set(data) != {"step_id"} or not isinstance(data["step_id"], str)
            or not re.fullmatch("[0-9a-f]{64}", data["step_id"])):
        raise ValidationError("Use the pending private connection step.")
    grant, record = _attempt(row, device_key, data["step_id"])
    if record.get("channel"):
        return status(row, device_key)
    channel = native_messaging.owner_dm_channel(row, grant)
    with transaction.atomic():
        row = _lock(row)
        grant, record = _attempt(row, device_key, data["step_id"])
        if not record.get("channel"):
            _save(row, {**record, "channel": str(channel)})
            runtime.audit("native.private_inbox.connected", grant=grant, channel=str(channel))
        return status(row, device_key)


@transaction.atomic
def cancel(row, device_key):
    row = _lock(row)
    record = _record(row)
    if record and not record.get("channel"):
        if record.get("expires", 0) > timezone.now().timestamp() and record.get("device") != device_key:
            raise PermissionDenied("Cancel on the device that started this connection.")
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

    def fingerprint(self):
        return self.revision


def binding(row, channel, *, relay=True):
    grant, context = _context(row, relay=relay)
    record = _record(row)
    if not channel or record.get("channel") != str(channel) or record.get("context") != context:
        raise NotFound(UNAVAILABLE)
    if relay and native_messaging.owner_dm_channel(row, grant) != record["channel"]:
        raise PermissionDenied(UNAVAILABLE)
    return Binding(row, grant, str(channel), canonical_hash([context, str(channel), record["nonce"]]))


def require_current(previous):
    current = binding(_lock(previous.installation), previous.channel, relay=False)
    dot_matrix.require_revision(current, previous.revision)
    if recipient_revision(current.installation) != recipient_revision(previous.installation):
        raise PermissionDenied(UNAVAILABLE)
    return current


def _digest(token):
    return salted_hmac("mlai.private-inbox.key", token, algorithm="sha256").hexdigest()


def issue_key(row, data):
    """Reveal the key once to a verified device. No recoverable token is persisted."""
    if not isinstance(data, dict) or set(data) != {"replace"} or type(data["replace"]) is not bool:
        raise ValidationError("Choose whether to replace the existing key.")
    previous = binding(row, _record(row).get("channel"))
    with transaction.atomic():
        current = require_current(previous)
        row = current.installation
        record = _record(row)
        if record.get("digest") and not data["replace"]:
            raise ExistingKey()
        if record.get("digest"):
            # A replacement connector may only pick up future turns. Retain owner history.
            from . import private_inbox_transport
            private_inbox_transport.retire_requests(current)
        token = PROVIDERS[row.app_id] + secrets.token_urlsafe(32)
        _save(row, {**record, "digest": _digest(token)})
        runtime.audit("native.private_inbox.key_issued", grant=current.grant, replaced=bool(record.get("digest")))
        return token


def connector_scope(app_id, credential):
    if app_id not in PROVIDERS or not re.fullmatch(PROVIDERS[app_id].encode() + rb"[A-Za-z0-9_-]{43}", credential):
        return None
    if not configured(app_id):
        return None
    digest = _digest(credential)
    rows = AgentInstallation.objects.filter(app_id=app_id, state="active", is_active=True,
        native_cursor__private_inbox__digest=digest).only("pk", "owner_id", "community_id", "native_cursor")
    matches = list(rows[:2])
    if len(matches) != 1 or not available(app_id, matches[0].owner_id, matches[0].community_id):
        return None
    return app_id, matches[0].pk, digest


def callback_binding(scope):
    """Recheck the exact credential, signed device, membership and two-person room on each tool call."""
    app_id, pk, digest = scope
    row = AgentInstallation.objects.filter(pk=pk, app_id=app_id, is_active=True, state="active").first()
    if not row or not secrets.compare_digest(_record(row).get("digest", ""), digest):
        return None
    current = require_current(binding(row, _record(row).get("channel")))
    if not secrets.compare_digest(_record(current.installation).get("digest", ""), digest):
        return None
    return current
