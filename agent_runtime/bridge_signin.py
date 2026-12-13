"""One-click provider sign-in through an MLAI-hosted BridgeV2 bridge.

The owner signs in to the provider in a private window inside MLAI Chat. The
bridge supplies the page and the script that reads the session; the client
posts what the script returned to this API, which forwards it once to the
private bridge. Provider credentials are never stored, cached or logged here:
they live only in the bridge's own database on the bridge host.

The backend acts on the bridge homeserver through its appservice token as one
passwordless account per owner (``@mlai-u<user id>:<server>``). MLAI keeps an
append-only record of each link in ``AgentAuditEvent`` (Matrix room, members,
starting point), so no schema change is needed. Both the bridge and its
homeserver are reachable only from this backend.
"""

import hashlib
import json
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from math import ceil
from urllib.parse import quote, urlsplit

import requests
from django.conf import settings
from django.core.cache import caches
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from urllib3.exceptions import HTTPError

from . import bridge_selection, dot_link, dot_matrix, runtime
from .models import AgentAuditEvent

logger = logging.getLogger(__name__)
cache = caches["dot_link"]

METHOD = "bridge-signin-v1"
# SHA-256 of the reviewed, pinned chatgpt-dots login.go extraction script.
DOT_EXTRACT_SHA256 = "02f6a70dc9112bf79d2648094c19f506504ab818118a47c321349de41adcb23e"
TTL = 900
MAX_RESPONSE_BYTES = 512 * 1024


@dataclass(frozen=True)
class Provider:
    """How one provider's bridge signs in and names the accounts in a conversation room."""

    name: str  # What the owner calls the provider, for sentences shown to them.
    flow: str  # The bridge's login flow id.
    ghost_prefix: str  # Start of every account the bridge creates on the private homeserver.
    # The bridge names its ghosts from escaped network ids (":" becomes "=3a"). For ChatGPT,
    # "dot:<account>:<dot>" is the Dot and "human:<account>:<user>" is the owner's own ChatGPT account
    # (their messages sent from ChatGPT).
    agent_ghost: str
    self_ghost: str


DEFAULT_PROVIDER = "openai-dot"
# These are private adapter contracts. A catalog entry never enables a transport.
PROVIDERS = {
    DEFAULT_PROVIDER: Provider("ChatGPT", "cookies", "@chatgpt-dots_", "dot=3a", "human=3a"),
    "grok-bot": Provider("Grok Bot", "link", "@grok-bot_", "bot=3a", "self=3a"),
    "meta-muse": Provider("Muse", "code", "@meta-muse_", "main=3a", "self=3a"),
}
SELECTABLE_PROVIDERS = frozenset({"grok-bot", "meta-muse"})
LINKED = "native.bridge.linked"
UNLINKED = "native.bridge.unlinked"
STATE = "native.bridge.state"
RECORDS = (LINKED, UNLINKED, STATE)
STEP_TYPES = {"cookies", "user_input", "display_and_wait"}
TOKEN = re.compile(r"^[A-Za-z0-9._:~-]{1,255}$")
FIELD = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
MXID = re.compile(r"^@[a-z0-9._=/+-]{1,200}:[A-Za-z0-9.:-]{1,200}$")
ROOM = re.compile(r"^![^\s\x00-\x1f]{1,250}$")
SERVER = re.compile(r"^[A-Za-z0-9.-]{1,200}(:[0-9]{1,5})?$")
EXPIRED = "This sign-in has expired or changed. Start again."
NOT_AVAILABLE = "One-click sign-in is not available for this connection."


class SignInFailed(ValidationError):
    """The provider or bridge refused this sign-in. The message is safe to show the owner."""


# Configuration ----------------------------------------------------------------

def _bridge(app_id):
    """One provider's bridge address and secret.

    ``AGENT_RUNTIME_BRIDGES`` maps an app id to ``{"provision_url", "provision_secret", "ghost_prefix"}``.
    The first bridge predates that setting and keeps its own three settings.
    """
    bridges = getattr(settings, "AGENT_RUNTIME_BRIDGES", None)
    entry = bridges.get(app_id) if isinstance(bridges, dict) else None
    if isinstance(entry, dict):
        return entry
    if app_id == DEFAULT_PROVIDER:
        return {"provision_url": getattr(settings, "AGENT_RUNTIME_BRIDGE_PROVISION_URL", ""),
                "provision_secret": getattr(settings, "AGENT_RUNTIME_BRIDGE_PROVISION_SECRET", ""),
                "ghost_prefix": getattr(settings, "AGENT_RUNTIME_BRIDGE_GHOST_PREFIX", "")}
    return {}


def _provision_origin(app_id=DEFAULT_PROVIDER):
    return dot_link.checked_url(str(_bridge(app_id).get("provision_url") or ""), origin=True)


def _provision_secret(app_id=DEFAULT_PROVIDER):
    return str(_bridge(app_id).get("provision_secret") or "")


def _ghost_prefix(app_id=DEFAULT_PROVIDER):
    configured_prefix = _bridge(app_id).get("ghost_prefix")
    if isinstance(configured_prefix, str) and configured_prefix:
        return configured_prefix
    known = PROVIDERS.get(app_id)
    return known.ghost_prefix if known else ""


def provider_name(installation):
    """The provider's name for sentences shown to the owner."""
    known = PROVIDERS.get(getattr(installation, "app_id", None))
    return known.name if known else "The provider"


def _matrix_origin():
    return dot_link.checked_url(str(getattr(settings, "AGENT_RUNTIME_DOT_MATRIX_ORIGIN", "")), origin=True)


def _server():
    return str(getattr(settings, "AGENT_RUNTIME_BRIDGE_MATRIX_SERVER", ""))


def configured(app_id=DEFAULT_PROVIDER):
    return bool(app_id in PROVIDERS and _provision_origin(app_id) and _matrix_origin()
                and len(_provision_secret(app_id)) >= 32 and _ghost_prefix(app_id).startswith("@")
                and len(str(getattr(settings, "AGENT_RUNTIME_BRIDGE_MATRIX_TOKEN", ""))) >= 32
                and SERVER.fullmatch(_server()))


def switched_on(app_id=DEFAULT_PROVIDER):
    """Each provider is off unless the operator names it, beside the one switch for all of them."""
    return bool(getattr(settings, "AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED", False)
                and app_id in getattr(settings, "AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS", (DEFAULT_PROVIDER,))
                and configured(app_id))


def enabled_for_owner(app_id, owner_id):
    """Apply the independent provider pilot lists or the explicit Dot member rollout."""
    if (app_id == DEFAULT_PROVIDER and getattr(settings, "AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS_ENABLED", False)
            and str(owner_id).isascii() and str(owner_id).isdecimal() and int(owner_id) > 0):
        return switched_on(app_id)
    if app_id in SELECTABLE_PROVIDERS:
        members = _bridge(app_id).get("users")
        return switched_on(app_id) and isinstance(members, list) and str(owner_id) in members
    return switched_on(app_id) and str(owner_id) in getattr(settings, "AGENT_RUNTIME_BRIDGE_SIGNIN_USERS", ())


def enabled_for(installation):
    """Return whether this installation owner is admitted to the hosted provider."""
    owner_id = getattr(installation, "owner_id", None)
    return owner_id is not None and enabled_for_owner(installation.app_id, owner_id)


def owner_account(installation):
    """The owner's private, passwordless account on the bridge homeserver."""
    return f"@mlai-u{int(installation.owner_id)}:{_server()}"


# Bridge host calls -----------------------------------------------------------

def _call(method, url, *, token, params=None, body=None):
    """One bounded JSON call to the private bridge host. Returns (status, object)."""
    try:
        with requests.request(method, url, headers={"Authorization": "Bearer " + token}, params=params,
                              json=body, timeout=(3, 30), allow_redirects=False, stream=True,
                              verify=settings.AGENT_RUNTIME_DOT_MATRIX_CA_FILE or True) as response:
            status = response.status_code
            data = response.raw.read(MAX_RESPONSE_BYTES + 1, decode_content=True)
        if len(data) > MAX_RESPONSE_BYTES:
            raise dot_matrix.BridgeUnavailable()
        result = json.loads(data) if data else {}
        if not isinstance(result, dict):
            raise dot_matrix.BridgeUnavailable()
        return status, result
    except (requests.RequestException, HTTPError, OSError, ValueError):
        raise dot_matrix.BridgeUnavailable() from None


def _taken(app_id):
    return f"That {PROVIDERS[app_id].name} account is already connected to another MLAI member."


def _refusal(result, app_id=DEFAULT_PROVIDER):
    message = result.get("error")
    if app_id == DEFAULT_PROVIDER:
        # Only known response shapes select product copy. Never relay upstream text.
        if result.get("errcode") == "FI.MAU.CHATGPT_DOTS.NO_DOT":
            return "Create a Dot in ChatGPT, send it a message, then connect it here."
        if result.get("errcode") == "M_BAD_STATE":
            if message == "Send a message to your Dot in ChatGPT first, then connect again.":
                return "Send your Dot a message in ChatGPT, then connect it here."
            if message == "No Dot is selected in ChatGPT. Pick your Dot at chatgpt.com/dots, then connect again.":
                return "Select your primary Dot in ChatGPT, send it a message, then connect it here."
    if isinstance(message, str) and "already connected to another" in message:
        return _taken(app_id)
    # Upstream errors may include the submitted URL, code, cookie or token.
    return f"{PROVIDERS[app_id].name} did not accept this sign-in. Please try again."


def provision(method, path, user, *, body=None, params=None, app_id=DEFAULT_PROVIDER):
    """Call one bridge's provisioning API (v3, plain-text instructions) as one homeserver user."""
    origin = _provision_origin(app_id)
    if app_id not in PROVIDERS or not origin:
        raise dot_matrix.BridgeUnavailable()
    status, result = _call(method, f"{origin}/_matrix/provision/{path}", token=_provision_secret(app_id),
                           params={**(params or {}), "user_id": user}, body=body)
    if status == 200:
        return result
    if path.startswith("v3/logout/"):
        if status == 404:
            return {}
        raise dot_matrix.BridgeUnavailable()
    if status == 404 and path.startswith("v3/login/"):
        raise SignInFailed(EXPIRED)
    if status in {400, 403, 409, 422}:
        raise SignInFailed(_refusal(result, app_id))
    raise dot_matrix.BridgeUnavailable()


def matrix(method, path, user, *, body=None, params=None, allow=()):
    """Call the bridge homeserver as ``user`` through the backend's appservice token."""
    status, result = _call(method, f"{_matrix_origin()}/_matrix/client/v3/{path}",
                           token=settings.AGENT_RUNTIME_BRIDGE_MATRIX_TOKEN,
                           params={**(params or {}), "user_id": user}, body=body)
    if status == 200 or status in allow:
        return status, result
    raise dot_matrix.BridgeUnavailable()


def ensure_account(user):
    status, result = matrix("POST", "register", user, allow=(400,), body={
        "type": "m.login.application_service", "username": user[1:].split(":", 1)[0], "inhibit_login": True})
    if status == 400 and result.get("errcode") != "M_USER_IN_USE":
        raise dot_matrix.BridgeUnavailable()


def _logout(user, login, app_id=DEFAULT_PROVIDER):
    provision("POST", f"v3/logout/{quote(login, safe='')}", user, app_id=app_id)



# Link records ----------------------------------------------------------------

def _records(installation):
    return AgentAuditEvent.objects.filter(grant__installation_id=installation.pk, event_type__in=RECORDS)


def has_link_history(installation):
    """After a one-click link, an old file or legacy broker must never restore access."""
    return _records(installation).filter(event_type=LINKED).exists()


def _latest_binding(rows):
    return rows.filter(event_type__in=(LINKED, UNLINKED)).order_by("-pk").first()


def record(installation):
    """The live link record: (metadata or None, "connected" | "reconnect_required" | "none")."""
    rows = _records(installation)
    binding = _latest_binding(rows)
    if binding is None or binding.event_type == UNLINKED:
        return None, "none"
    state = rows.filter(event_type=STATE).order_by("-pk").first()
    reconnect = state is not None and state.pk > binding.pk and state.metadata.get("state") == "reconnect_required"
    return binding.metadata, "reconnect_required" if reconnect else "connected"


def _matching_links(installation, key, value):
    """Only current links match. Ignore superseded records and other provider login namespaces."""
    rows = (AgentAuditEvent.objects.filter(event_type=LINKED, **{f"metadata__{key}": value})
            .exclude(grant__installation_id=installation.pk).select_related("grant__installation"))
    seen = set()
    for row in rows:
        candidate = row.grant.installation
        if candidate.pk in seen or key in {"login", "dot"} and candidate.app_id != installation.app_id:
            continue
        seen.add(candidate.pk)
        current, _ = record(candidate)
        if current and current.get(key) == value:
            yield candidate


def _bound_elsewhere(installation, **match):
    return any(next(_matching_links(installation, key, value), None) is not None for key, value in match.items())


def _valid(installation, linked):
    try:
        channel, room, human, dot = (linked[key] for key in ("channel", "room", "human", "dot"))
        since, services, login = linked["since_ms"], linked.get("service_users", []), linked["login"]
        return (all(isinstance(value, str) for value in (channel, room, human, dot, login))
                and str(uuid.UUID(channel)) == channel and ROOM.fullmatch(room) is not None
                and linked.get("provider", DEFAULT_PROVIDER) == installation.app_id
                and human == owner_account(installation) and dot != human and TOKEN.fullmatch(login) is not None
                and isinstance(services, list) and len(services) <= 2
                and all(isinstance(user, str) and MXID.fullmatch(user) for user in (dot, *services))
                and type(since) is int and since > 0
                and bool(_verified_provider_owner(linked)))
    except (KeyError, TypeError, ValueError):
        return False


def binding_for(installation):
    """The owner's private bridge room, or None before sign-in and after disconnect."""
    if not enabled_for(installation):
        return None
    linked, _ = record(installation)
    if linked is None:
        return None
    if not _valid(installation, linked):
        raise dot_matrix.BridgeUnavailable()
    return linked_binding(linked)


def _ghost_identity(mxid, app_id=DEFAULT_PROVIDER):
    """Decode the BridgeV2 ghost's network identity using mautrix localpart escaping."""
    prefix = _ghost_prefix(app_id)
    local, _, server = mxid.partition(":")
    if not prefix or server != _server() or not local.startswith(prefix):
        return ()
    encoded = local[len(prefix):]
    if not re.fullmatch(r"(?:[a-z0-9.\-]|=[0-9a-f]{2}|_[a-z_])+", encoded):
        return ()
    data = bytearray()
    for token in re.findall(r"=[0-9a-f]{2}|_[a-z_]|.", encoded):
        if token.startswith("="):
            data.append(int(token[1:], 16))
        else:
            data.extend((token[1:].upper() if token.startswith("_") else token).encode("ascii"))
    try:
        fields = data.decode().split(":")
    except UnicodeDecodeError:
        return ()
    return fields if len(fields) == 3 and all(fields) else ()


def _link_provider(linked):
    """The provider a link record was made for. Records from before other providers name none."""
    app_id = linked.get("provider")
    return app_id if app_id in PROVIDERS else DEFAULT_PROVIDER


def _verified_provider_owner(linked):
    app_id = _link_provider(linked)
    # The kind is the first field of the network id: the ghost marker without its escaped colon.
    agent_kind, self_kind = (marker.removesuffix("=3a") for marker in
                             (PROVIDERS[app_id].agent_ghost, PROVIDERS[app_id].self_ghost))
    dot = _ghost_identity(linked["dot"], app_id)
    if not dot or dot[0] != agent_kind:
        return ""
    matches = []
    for ghost in linked.get("service_users", []):
        identity = _ghost_identity(ghost, app_id)
        if identity and identity[0] == self_kind and identity[1] == dot[1]:
            login = hashlib.sha256((identity[1] + "\0" + identity[2]).encode()).hexdigest()
            if secrets.compare_digest(login, linked["login"]):
                matches.append(ghost)
    return matches[0] if len(matches) == 1 else ""


def linked_binding(linked):
    """Construct the Matrix binding from a validated current link record."""
    return dot_matrix.Binding(
        _matrix_origin(), linked["channel"], linked["room"], linked["human"], linked["dot"], linked["since_ms"],
        settings.AGENT_RUNTIME_BRIDGE_MATRIX_TOKEN, tuple(sorted(linked.get("service_users", []))),
        bool(linked.get("retire_legacy_watch")), act_as=linked["human"], provider_owner=_verified_provider_owner(linked),
        app_id=_link_provider(linked))


def connection(installation):
    """"connected", "reconnect_required" or "none"; None when one-click sign-in is off for this owner."""
    if not enabled_for(installation):
        return None
    linked, state = record(installation)
    return "reconnect_required" if linked and not _valid(installation, linked) else state


def payload_fields(installation):
    """What Apps & agents needs to offer Connect, Reconnect or the DM."""
    if not enabled_for(installation):
        return None
    linked, state = record(installation)
    if linked and not _valid(installation, linked):
        state = "reconnect_required"
    fields = {"native_link_available": True, "native_link_method": METHOD, "native_link_state": state}
    if linked is not None and _valid(installation, linked):
        fields["native_dm_channel_id"] = linked["channel"]
        fields["native_profile_available"] = True
        fields["native_profile_binding_revision"] = linked_binding(linked).fingerprint()
    return fields


def require_connected(installation):
    """Refuse new messages while the provider session has ended, so they never vanish silently."""
    if connection(installation) == "reconnect_required":
        raise ValidationError(
            f"{provider_name(installation)} signed this connection out. Reconnect it in Apps & agents to send.",
                              code="reconnect_required")


# Sign-in ---------------------------------------------------------------------

def _pending_key(installation):
    return f"bridge-signin:{installation.pk}"


def _step(result, app_id=DEFAULT_PROVIDER, *, nonce=None):
    """Pass the bridge's step to the client, without the bridge's internal login handle."""
    kind = result.get("type")
    login, step, txn = result.get("login_id"), result.get("step_id"), result.get("txn_id")
    if (not isinstance(kind, str) or kind not in STEP_TYPES or not isinstance(login, str) or not TOKEN.fullmatch(login)
            or not isinstance(step, str) or not TOKEN.fullmatch(step) or not isinstance(result.get(kind), dict)
            or (txn is not None and (not isinstance(txn, str) or not TOKEN.fullmatch(txn)))):
        raise dot_matrix.BridgeUnavailable()
    instructions = result.get("instructions")
    nonce = nonce or secrets.token_hex(24)
    public_id = hashlib.sha256((nonce + "\0" + step).encode()).hexdigest()
    public = {"type": kind, "step_id": public_id, kind: result[kind],
              "instructions": instructions[:1000] if isinstance(instructions, str) else ""}
    private = {"login": login, "step": step, "public_step": public_id, "nonce": nonce, "type": kind, "txn": txn}
    if app_id == DEFAULT_PROVIDER:
        if kind != "cookies":
            raise dot_matrix.BridgeUnavailable()
        url = result[kind].get("url")
        if not isinstance(url, str) or not url.isascii() or not url.isprintable() or any(c.isspace() for c in url):
            raise dot_matrix.BridgeUnavailable()
        try:
            parsed = urlsplit(url)
            valid = (parsed.scheme == "https" and parsed.netloc.lower() in {"chatgpt.com", "chatgpt.com:443"}
                     and parsed.username is None and parsed.password is None and parsed.port in (None, 443)
                     and "\\" not in url and parsed.path == "/auth/login" and not parsed.query and not parsed.fragment)
        except ValueError:
            valid = False
        if not valid:
            raise dot_matrix.BridgeUnavailable()
        script = result[kind].get("extract_js")
        if not isinstance(script, str) or hashlib.sha256(script.encode()).hexdigest() != DOT_EXTRACT_SHA256:
            raise dot_matrix.BridgeUnavailable()
        fields = result[kind].get("fields")
        if (not isinstance(fields, list) or len(fields) != 2 or not all(isinstance(f, dict) for f in fields)
                or sorted(str(f.get("id")) for f in fields) != ["access_token", "session_token"]):
            raise dot_matrix.BridgeUnavailable()
        private["field_ids"] = ["access_token", "session_token"]
    elif app_id in SELECTABLE_PROVIDERS:
        if kind == "display_and_wait":
            shown = result[kind]
            if shown.get("type") != "nothing":
                data = shown.get("data")
                if not isinstance(data, str) or not 0 < len(data) <= 2048:
                    raise dot_matrix.BridgeUnavailable()
                if not (shown.get("type") == "code" and re.fullmatch(r"[A-Za-z0-9 -]{1,64}", data)):
                    try:
                        url = urlsplit(data)
                    except ValueError:
                        raise dot_matrix.BridgeUnavailable() from None
                    origins = _bridge(app_id).get("sign_in_origins")
                    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
                            or "\\" in data or any(ord(char) < 33 for char in data)
                            or not isinstance(origins, list) or f"https://{url.netloc}" not in origins):
                        raise dot_matrix.BridgeUnavailable()
        elif kind == "user_input" and app_id == "meta-muse":
            fields = result[kind].get("fields")
            if not isinstance(fields, list) or not 1 <= len(fields) <= 8 or not all(isinstance(f, dict)
                    and isinstance(f.get("id"), str) and FIELD.fullmatch(f["id"])
                    and isinstance(f.get("name"), str) and f["name"].strip()
                    and f.get("type") in {"username", "password", "phone_number", "email", "2fa_code", "token"}
                    for f in fields):
                raise dot_matrix.BridgeUnavailable()
            private["field_ids"] = [f["id"] for f in fields]
            if len(set(private["field_ids"])) != len(fields):
                raise dot_matrix.BridgeUnavailable()
        else:
            raise dot_matrix.BridgeUnavailable()
    return private, public


def _cancel_pending(installation, user):
    pending = cache.get(_pending_key(installation))
    cache.delete(_pending_key(installation))
    if isinstance(pending, dict) and not pending.get("reuse") and isinstance(pending.get("login"), str):
        try:
            provision("POST", f"v3/login/cancel/{quote(pending['login'], safe='')}", user,
                      app_id=installation.app_id)
        except (SignInFailed, dot_matrix.BridgeUnavailable):
            pass


@bridge_selection.serialized_attempt
def start(installation, device_key=""):
    """Begin a provider sign-in for the Dot's owner from any of their verified devices.

    The ChatGPT session lives on the bridge, so it belongs to the owner's account, not to one device.
    The attempt is bound to the device that started it, and only that device can finish it.
    A new start replaces any earlier attempt.
    """
    if not enabled_for(installation):
        raise PermissionDenied(NOT_AVAILABLE)
    _, context = dot_link.current(installation)
    user = owner_account(installation)
    ensure_account(user)
    pending = cache.get(_pending_key(installation))
    if isinstance(pending, dict) and pending.get("device", "") != device_key:
        raise PermissionDenied("Finish the current connection on the device that started it.")
    if isinstance(pending, dict) and pending.get("signed_in"):
        bridge_selection.abandon(installation, pending)
    _cancel_pending(installation, user)
    linked, _ = record(installation)
    if linked is None and installation.app_id == "grok-bot":
        login = bridge_selection.reusable_login(installation)
        if login is not None:
            step_id = "existing-" + secrets.token_hex(16)
            pending = {"login": login, "reuse": True, "step": step_id, "public_step": step_id, "type": "display_and_wait",
                       "device": device_key, "context": context}
            cache.set(_pending_key(installation), pending, TTL)
            return {"method": METHOD, "expires_in": TTL,
                    "step": {"type": "display_and_wait", "step_id": step_id, "display_and_wait": {"type": "nothing"},
                             "instructions": "Finding your connected Grok bots."}}
    # Signing in again reuses the bridge login, which keeps the same room and DM.
    params = {"login_id": linked["login"]} if linked and isinstance(linked.get("login"), str) else None
    result = provision("POST", f"v3/login/start/{PROVIDERS[installation.app_id].flow}", user, params=params,
                       app_id=installation.app_id)
    private, public = _step(result, installation.app_id)
    cache.set(_pending_key(installation), {**private, "context": context, "device": device_key}, TTL)
    return {"method": METHOD, "step": public, "expires_in": TTL}


def _fields(data):
    if (not isinstance(data, dict) or not 1 <= len(data) <= 16 or not all(
            isinstance(key, str) and FIELD.fullmatch(key) and isinstance(value, str)
            and 1 <= len(value) <= 16384 and "\x00" not in value for key, value in data.items())):
        raise ValidationError("The sign-in did not finish. Please try again.")
    return data


@bridge_selection.serialized_attempt
def submit(installation, data, device_key=""):
    """Forward one completed step from the device that started it. Field values go to the bridge and nowhere else."""
    if not enabled_for(installation):
        raise PermissionDenied(NOT_AVAILABLE)
    if (not isinstance(data, dict) or not {"step_id"} <= set(data) <= {"step_id", "fields"}
            or not isinstance(data["step_id"], str)):
        raise ValidationError("The sign-in did not finish. Please try again.")
    grant, context = dot_link.current(installation)
    pending = cache.get(_pending_key(installation))
    if (not isinstance(pending, dict) or pending.get("context") != context
            or pending.get("device", "") != device_key
            or not isinstance(pending.get("login"), str) or pending.get("public_step") != data["step_id"]):
        raise PermissionDenied(EXPIRED)
    dot_link.lock_current_grant(grant, context)
    waiting = pending["type"] == "display_and_wait"
    if waiting == ("fields" in data):
        raise ValidationError("The sign-in did not finish. Please try again.")
    if pending.get("reuse"):
        return bridge_selection.signed_in(installation, pending["login"], context, device_key)
    body = None if waiting else _fields(data["fields"])
    if "field_ids" in pending and set(body or {}) != set(pending["field_ids"]):
        raise ValidationError("Complete only the fields requested by the provider.")
    user = owner_account(installation)
    path = "v3/login/step/{}/{}/{}".format(*(quote(pending[key], safe="") for key in ("login", "step", "type")))
    try:
        # txn_id lets the bridge recognise a retried submit instead of applying it twice.
        result = provision("POST", path, user, body=body, app_id=installation.app_id,
                           params={"txn_id": pending["txn"]} if pending.get("txn") else None)
    except SignInFailed:
        cache.delete(_pending_key(installation))
        raise
    if result.get("type") != "complete":
        private, public = _step(result, installation.app_id, nonce=pending["nonce"])
        cache.set(_pending_key(installation), {**private, "context": context, "device": device_key}, TTL)
        return {"linked": False, "state": "signing_in", "step": public}
    complete = result.get("complete")
    login = complete.get("user_login_id") if isinstance(complete, dict) else None
    if not isinstance(login, str) or not TOKEN.fullmatch(login):
        raise dot_matrix.BridgeUnavailable()
    return bridge_selection.signed_in(installation, login, context, device_key)



@bridge_selection.serialized_attempt
def cancel(installation, device_key=""):
    """The owner closed the sign-in window: end the half-finished bridge login."""
    if not enabled_for(installation):
        raise PermissionDenied(NOT_AVAILABLE)
    dot_link.current(installation)
    pending = cache.get(_pending_key(installation))
    if isinstance(pending, dict):
        if pending.get("device") != device_key:
            raise PermissionDenied(EXPIRED)
        if pending.get("signed_in"):
            bridge_selection.abandon(installation, pending)
            return _public_state(installation)
    _cancel_pending(installation, owner_account(installation))
    return _public_state(installation)


def _rooms(user, bot, app_id=DEFAULT_PROVIDER):
    """The one private room that holds the owner, one agent ghost, and at most the bridge bot and the owner's own ghost."""
    prefix, known = _ghost_prefix(app_id), PROVIDERS[app_id]
    # Synapse answers an identical sync from a cache for a while, which would hide a just-sent invite.
    # A filter field that matches nothing makes every request distinct without changing the answer.
    _, synced = matrix("GET", "sync", user, params={"timeout": "0", "filter": json.dumps(
        {"room": {"timeline": {"limit": 1}, "state": {"lazy_load_members": True}}, "presence": {"types": []},
         "account_data": {"not_types": [f"au.mlai.poll.{secrets.token_hex(8)}"]}})})
    rooms = synced.get("rooms") if isinstance(synced.get("rooms"), dict) else {}
    invites = rooms.get("invite") or {}
    if not isinstance(invites, dict):
        raise dot_matrix.BridgeUnavailable()
    for room, invitation in list(invites.items())[:20]:
        if app_id in PROVIDERS:
            state = invitation.get("invite_state") if isinstance(invitation, dict) else None
            events = state.get("events", []) if isinstance(state, dict) else []
            if not isinstance(events, list) or not any(isinstance(e, dict) and e.get("type") == "m.room.member"
                    and (e.get("sender") == bot or app_id == DEFAULT_PROVIDER and isinstance(e.get("sender"), str)
                         and _ghost_identity(e["sender"], app_id)[:1] == ["dot"]) and e.get("state_key") == user
                    and isinstance(e.get("content"), dict) and e["content"].get("membership") == "invite" for e in events):
                continue
        if isinstance(room, str) and ROOM.fullmatch(room):
            # The bridge invites the owner into the Dot's room. Only bridge accounts exist on this homeserver.
            matrix("POST", f"rooms/{quote(room, safe='')}/join", user, body={}, allow=(403, 404))
    _, joined = matrix("GET", "joined_rooms", user)
    found = []
    joined_rooms = joined.get("joined_rooms")
    if not isinstance(joined_rooms, list) or app_id in SELECTABLE_PROVIDERS and len(joined_rooms) > 50:
        raise dot_matrix.BridgeUnavailable()
    for room in joined_rooms[:50]:
        if not isinstance(room, str) or not ROOM.fullmatch(room):
            continue
        _, members = matrix("GET", f"rooms/{quote(room, safe='')}/members", user)
        present = {event.get("state_key") for event in members.get("chunk") or []
                   if isinstance(event, dict) and isinstance(event.get("content"), dict)
                   and event["content"].get("membership") in {"join", "invite"}}
        ghosts = {member for member in present if isinstance(member, str) and member.startswith(prefix)}
        dots = [ghost for ghost in ghosts if ghost[len(prefix):].startswith(known.agent_ghost)]
        selves = [ghost for ghost in ghosts if ghost[len(prefix):].startswith(known.self_ghost)]
        others = present - ghosts - {user, bot}
        if (len(dots) == 1 and len(selves) <= 1 and ghosts == set(dots) | set(selves) and user in present
                and not others and all(MXID.fullmatch(ghost) for ghost in ghosts)):
            found.append((room, dots[0], [bot] * (bot in present) + selves))
    return found


def _public_state(installation):
    linked, state = record(installation)
    if linked is None:
        return {"linked": False, "state": "none"}
    if not _valid(installation, linked):
        return {"linked": False, "state": "reconnect_required"}
    return {"linked": state == "connected", "state": state, "native_dm_channel_id": linked["channel"]}


def _bind(installation, grant, login, candidate, *, receipt=""):
    user = owner_account(installation)
    room, dot, services = candidate
    previous, _ = record(installation)
    keep = (previous is not None and _valid(installation, previous)
            and (previous["dot"], previous["login"]) == (dot, login)
            and previous["human"] == user)
    if previous and not keep and (previous.get("login"), previous.get("dot"), previous.get("human")) != (login, dot, user):
        raise PermissionDenied("Remove the existing connection before linking a different agent.")
    from .native_messaging import owner_dm_channel
    from .policy import AgentPermissionDenied
    try:
        channel = previous["channel"] if keep else owner_dm_channel(installation, grant)
    except AgentPermissionDenied:
        raise PermissionDenied("Dot conversations are not switched on for this community yet.") from None
    if _bound_elsewhere(installation, room=room) or _bound_elsewhere(installation, channel=channel):
        raise PermissionDenied("This conversation already belongs to another connection.")
    # A first link starts the MLAI timeline now. Signing in again keeps the same starting point.
    since = previous["since_ms"] if keep else ceil(timezone.now().timestamp() * 1000)
    dot_matrix.Binding(_matrix_origin(), channel, room, user, dot, since, settings.AGENT_RUNTIME_BRIDGE_MATRIX_TOKEN,
                       tuple(sorted(services)), act_as=user, app_id=installation.app_id).verify_room()
    runtime.audit(LINKED, grant=grant, room=room, channel=channel, human=user, dot=dot, login=login,
                  service_users=sorted(services), since_ms=since, provider=installation.app_id,
                  provider_name_default=previous.get("provider_name_default", False) if keep else True,
                  **({"choice_receipt": receipt} if receipt else {}))
    return True


# The Dot's picture -----------------------------------------------------------

MXC = re.compile(r"^mxc://([A-Za-z0-9.:-]{1,200})/([A-Za-z0-9_-]{1,255})$")
MAX_PICTURE_BYTES = 5 * 1024 * 1024
PICTURE_TYPES = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
                 (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"))


def picture_type(data):
    """The image type from the file's own bytes; None for anything that is not a plain picture."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return next((kind for magic, kind in PICTURE_TYPES if data.startswith(magic)), None)


def _download(server, media, user):
    """One bounded authenticated-media download from the bridge homeserver. None when it is gone or too big."""
    url = f"{_matrix_origin()}/_matrix/client/v1/media/download/{quote(server, safe='')}/{quote(media, safe='')}"
    try:
        with requests.get(url, headers={"Authorization": "Bearer " + settings.AGENT_RUNTIME_BRIDGE_MATRIX_TOKEN},
                          params={"user_id": user, "allow_redirect": "false"}, timeout=(3, 30),
                          allow_redirects=False, stream=True,
                          verify=settings.AGENT_RUNTIME_DOT_MATRIX_CA_FILE or True) as response:
            if response.status_code == 404:
                return None
            if response.status_code != 200:
                raise dot_matrix.BridgeUnavailable()
            data = response.raw.read(MAX_PICTURE_BYTES + 1, decode_content=True)
    except (requests.RequestException, HTTPError, OSError):
        raise dot_matrix.BridgeUnavailable() from None
    return data if len(data) <= MAX_PICTURE_BYTES else None


def dot_picture(installation, *, publish_revision=None):
    """Read the connected Dot's verified picture from the private homeserver."""
    if not enabled_for(installation):
        raise PermissionDenied(NOT_AVAILABLE)
    dot_link.current(installation)
    linked, state = record(installation)
    if not linked or state != "connected" or not _valid(installation, linked):
        return None
    binding = linked_binding(linked)
    if publish_revision is not None and publish_revision != binding.fingerprint():
        return None
    binding.verify_room()
    status_code, profile = matrix("GET", f"profile/{quote(binding.dot, safe='')}", binding.human, allow=(404,))
    avatar = profile.get("avatar_url") if status_code == 200 else None
    picture = profile_picture(avatar, binding.human)
    dot_link.current(installation)
    latest, state = record(installation)
    if state != "connected" or latest != linked:
        return None
    return picture


def profile_picture(avatar, human):
    """Read a validated raster from the bound homeserver through its authenticated media path."""
    match = MXC.fullmatch(avatar) if isinstance(avatar, str) else None
    # Only media the bridge stored on its own homeserver; nothing else is fetched.
    if match is None or match.group(1) != _server():
        return None
    data = _download(match.group(1), match.group(2), human)
    kind = picture_type(data) if data else None
    return (data, kind) if kind else None


@bridge_selection.serialized_attempt
def status(installation, device_key=""):
    """Report the link, finishing a just-completed sign-in once the bridge has made the Dot's room."""
    if not enabled_for(installation):
        raise PermissionDenied(NOT_AVAILABLE)
    grant, context = dot_link.current(installation)
    pending = cache.get(_pending_key(installation))
    if isinstance(pending, dict) and pending.get("context") == context:
        if pending.get("signed_in"):
            if pending.get("device", "") != device_key:
                return {"linked": False, "state": "signing_in"}
            grant = dot_link.lock_current_grant(grant, context)
            return bridge_selection.resolve(installation, pending, grant)
        elif pending.get("login"):
            return {**_public_state(installation), "linked": False, "state": "signing_in"}
    return _public_state(installation)


@bridge_selection.serialized_attempt
def disconnect(installation):
    """Delete the provider session from the bridge and stop serving the room."""
    if not enabled_for(installation):
        raise PermissionDenied(NOT_AVAILABLE)
    grant, _ = dot_link.current(installation)
    user = owner_account(installation)
    pending = cache.get(_pending_key(installation))
    if isinstance(pending, dict) and pending.get("signed_in"):
        bridge_selection.abandon(installation, pending)
    _cancel_pending(installation, user)
    if installation.app_id in SELECTABLE_PROVIDERS:
        from .runtime import revoke_installation
        installation = revoke_installation(installation.pk, owner=installation.owner)
    linked, _ = record(installation)
    if linked and not bridge_selection.release(installation, "owner"):
        return {"linked": False, "state": "none", "session_cleanup": "pending"}
    return {"linked": False, "state": "none"}


def release(installation, *, reason):
    """Best effort for revoke and account removal: drop the bridge session while a grant still exists."""
    return bridge_selection.release(installation, reason)



# Scheduler -------------------------------------------------------------------

@bridge_selection.serialized_attempt
def _store_health(installation, original, event):
    # The network check ran outside the transaction. A reconnect or disconnect
    # that happened in the meantime supersedes this result, even for the same account.
    latest = _latest_binding(_records(installation))
    if latest is None or latest.pk != original.pk:
        return 0
    state = "connected" if event == "CONNECTED" else "reconnect_required"
    _, previous = record(installation)
    if previous == state:
        return 0
    reason = event if event in ("CONNECTED", "LOGGED_OUT", "BAD_CREDENTIALS") else "UNKNOWN"
    runtime.audit(STATE, grant=latest.grant, state=state, bridge_state=reason)
    return 1


def check_connections(*, limit=50):
    """Notice ended provider sessions so the owner sees Reconnect, and remove sessions of removed Dots."""
    live = tuple(app_id for app_id in PROVIDERS if configured(app_id))
    if not live:
        return 0
    # The scheduler ticks every few seconds; provider sessions need a look every five minutes.
    if not cache.add("bridge-signin:checked", 1, 300):
        return 0
    from .models import AgentInstallation
    changed = 0
    linked_ids = (AgentAuditEvent.objects.filter(event_type=LINKED, grant__installation__app_id__in=live)
                  .values_list("grant__installation_id", flat=True).distinct())
    limit = min(max(limit, 1), 100)
    offset_key = "bridge-signin:check-offset"
    offset = cache.get(offset_key, 0)
    inventory = AgentInstallation.objects.filter(pk__in=linked_ids).order_by("pk")
    batch = list(inventory[offset:offset + limit + 1])
    rows = batch[:limit]
    changed += bridge_selection.drain_abandoned(live, limit)
    for installation in rows:
        try:
            original = _latest_binding(_records(installation))
            if original is None or original.event_type != LINKED:
                continue
            if not installation.is_active or not enabled_for(installation):
                changed += int(release(installation, reason="inactive"))
                continue
            logins = provision("GET", "v3/whoami", owner_account(installation),
                               app_id=installation.app_id).get("logins")
            current = next((item for item in logins if isinstance(item, dict)
                            and item.get("id") == original.metadata["login"]), None) if isinstance(logins, list) else None
            bridge_state = current.get("state") if current else None
            event = bridge_state.get("state_event") if isinstance(bridge_state, dict) else None
            changed += _store_health(installation, original, event)
        except (dot_matrix.BridgeUnavailable, SignInFailed, KeyError, TypeError, AttributeError):
            logger.warning("Bridge connection check failed.", extra={"installation_id": str(installation.pk)})
    if len(batch) > limit:
        cache.set(offset_key, offset + limit, 3600)
        cache.delete("bridge-signin:checked")
    else:
        cache.delete(offset_key)
    return changed
