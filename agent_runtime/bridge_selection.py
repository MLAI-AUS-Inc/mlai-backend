"""Device-bound selection of a verified private conversation for a new personal bridge.

A pending session claim has a durable cleanup record. The browser receives only
display metadata and a per-attempt handle. The room and account are established
again from the private bridge when the handle is redeemed.
"""

import hashlib
import hmac
import secrets
import time
from contextlib import contextmanager
from datetime import timedelta
from functools import wraps
from urllib.parse import quote

from django.db import connection, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from . import dot_link, dot_matrix, runtime
from .models import AgentAuditEvent
from .sources import SourceUnavailable

CLAIMED = "native.bridge.selection_started"
CLOSED = "native.bridge.selection_closed"


@contextmanager
def _lock(namespace, key):
    """Serialize a link attempt or a provider account before reading its append-only records."""
    with transaction.atomic():
        if connection.vendor == "postgresql":
            bucket = int.from_bytes(hashlib.sha256(key.encode()).digest()[:4], "big", signed=True)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [namespace, bucket])
        elif connection.vendor != "sqlite":
            raise dot_matrix.BridgeUnavailable()
        yield


class RejectedAccount(Exception):
    """Commit upstream session cleanup before returning the member-facing refusal."""

    def __init__(self, error):
        super().__init__(error)
        self.error = error


def serialized_attempt(function):
    """Serialize the new providers' mutations with cancel and removal of the same installation."""
    @wraps(function)
    def wrapped(installation, *args, **kwargs):
        with _lock(1112689993, str(installation.pk)):
            try:
                return function(installation, *args, **kwargs)
            except RejectedAccount as exc:
                # Upstream already created a login. Keep its cleanup claim on a rejected reconnect.
                refusal = exc.error
        raise refusal
    return wrapped


def _account_lock(installation, login):
    return _lock(1112689994, installation.app_id + "\0" + login)


def _claims():
    closed = AgentAuditEvent.objects.filter(
        event_type=CLOSED, grant_id=OuterRef("grant_id"), metadata__attempt=OuterRef("metadata__attempt"))
    return (AgentAuditEvent.objects.filter(event_type=CLAIMED)
            .filter(~Exists(closed)).select_related("grant__installation"))


def _login_claims(installation, login):
    return _claims().filter(metadata__provider=installation.app_id, metadata__login=login)


def _close(grant, attempt):
    runtime.audit(CLOSED, grant=grant, attempt=attempt)


def _holders(installation, login):
    from . import bridge_signin as signin
    for row in signin._matching_links(installation, "login", login):
        yield row.owner_id
    for claim in _login_claims(installation, login).exclude(grant__installation_id=installation.pk):
        yield claim.grant.installation.owner_id


def reusable_login(installation):
    """Reuse exactly one healthy account already bound by this owner to a sibling Grok bot."""
    from . import bridge_signin as signin
    if installation.app_id != "grok-bot":
        return None
    owner = signin.owner_account(installation)
    rows = (AgentAuditEvent.objects.filter(event_type=signin.LINKED, metadata__provider="grok-bot",
                                          metadata__human=owner)
            .exclude(grant__installation_id=installation.pk).select_related("grant__installation"))
    accounts = set()
    seen = set()
    for row in rows:
        sibling = row.grant.installation
        if sibling.pk in seen or sibling.owner_id != installation.owner_id or not sibling.is_active:
            continue
        seen.add(sibling.pk)
        linked, state = signin.record(sibling)
        if linked and state == "connected" and signin._valid(sibling, linked):
            accounts.add(linked["login"])
    if len(accounts) != 1:
        return None
    login = accounts.pop()
    identity = signin.provision("GET", "v3/whoami", owner, app_id=installation.app_id)
    return login if _connected(identity, login) else None


def _connected(identity, login):
    sessions = identity.get("logins")
    return isinstance(sessions, list) and any(
        isinstance(s, dict) and s.get("id") == login and isinstance(s.get("state"), dict)
        and s["state"].get("state_event") == "CONNECTED" for s in sessions)


def signed_in(installation, login, context, device):
    from . import bridge_signin as signin
    grant, live_context = dot_link.current(installation)
    if live_context != context:
        raise PermissionDenied(signin.EXPIRED)
    previous, _ = signin.record(installation)
    grant = dot_link.lock_current_grant(grant, context)
    with _account_lock(installation, login):
        holders = list(_holders(installation, login))
        if any(owner != installation.owner_id for owner in holders) or (holders and installation.app_id != "grok-bot"):
            # This response must never terminate another member's valid account session.
            signin.cache.delete(signin._pending_key(installation))
            raise signin.SignInFailed(signin._taken(installation.app_id))
        attempt = secrets.token_hex(24)
        claim = runtime.audit(CLAIMED, grant=grant, provider=installation.app_id, login=login, attempt=attempt)
        if previous and previous["login"] != login:
            rejection = ValidationError("Remove the existing connection before linking a different account.")
        else:
            pending = {"context": context, "device": device, "signed_in": login, "attempt": attempt,
                       "deadline": time.time() + signin.TTL}
            signin.cache.set(signin._pending_key(installation), pending, signin.TTL)
            try:
                return resolve(installation, pending, grant)
            except (dot_matrix.BridgeUnavailable, SourceUnavailable):
                # The upstream login exists. Poll for a room once the relay or bridge recovers.
                return {"linked": False, "state": "finishing"}
            except (PermissionDenied, ValidationError) as exc:
                rejection = exc
        try:
            _end_claim(claim)
        except dot_matrix.BridgeUnavailable:
            pass  # Keep the durable claim for the cleanup worker.
        signin.cache.delete(signin._pending_key(installation))
    # Leave the account lock's savepoint normally so it retains the cleanup claim.
    raise RejectedAccount(rejection)


def _digest(*parts):
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _candidates(installation, login, attempt):
    from . import bridge_signin as signin
    app_id, user = installation.app_id, signin.owner_account(installation)
    identity = signin.provision("GET", "v3/whoami", user, app_id=app_id)
    bot = identity.get("bridge_bot")
    if not isinstance(bot, str) or not signin.MXID.fullmatch(bot) or bot.partition(":")[2] != signin._server():
        raise dot_matrix.BridgeUnavailable()
    if not _connected(identity, login):
        return {}
    linked, _ = signin.record(installation)
    choices = {}
    ghosts = set()
    for candidate in signin._rooms(user, bot, app_id):
        room, ghost, services = candidate
        if not signin._verified_provider_owner({"provider": app_id, "login": login, "dot": ghost,
                                                "service_users": services}):
            continue
        if linked and (linked["dot"] != ghost or linked["login"] != login):
            continue
        # A single ghost must identify exactly one room even when they have the same name.
        if ghost in ghosts:
            raise dot_matrix.BridgeUnavailable()
        ghosts.add(ghost)
        if signin._bound_elsewhere(installation, dot=ghost, room=room):
            continue
        handle = hmac.new(attempt.encode(), (room + "\0" + ghost).encode(), hashlib.sha256).hexdigest()
        choices[handle] = candidate
    return choices


def resolve(installation, pending, grant, selected=None):
    """Rediscover every eligible upstream room; never accept a room or ghost supplied by the client."""
    from . import bridge_signin as signin
    login = pending["signed_in"]
    with _account_lock(installation, login):
        if any(owner != installation.owner_id for owner in _holders(installation, login)):
            raise PermissionDenied(signin.EXPIRED)
        choices = _candidates(installation, login, pending["attempt"])
        if selected is not None and (not isinstance(selected, str) or selected not in choices):
            raise PermissionDenied(signin.EXPIRED)
        if not choices:
            return {"linked": False, "state": "finishing"}
        if len(choices) > 1 and installation.app_id != "grok-bot":
            return {"linked": False, "state": "finishing"}
        if selected is None and (len(choices) > 1 or pending.get("choice_required")):
            if not pending.get("choice_required"):
                pending["choice_required"] = True
                remaining = int(pending["deadline"] - time.time())
                if remaining <= 0:
                    raise PermissionDenied(signin.EXPIRED)
                signin.cache.set(signin._pending_key(installation), pending, remaining)
            public = []
            for handle, (_, ghost, _) in choices.items():
                _, profile = signin.matrix("GET", f"profile/{quote(ghost, safe='')}", signin.owner_account(installation),
                                           allow=(404,))
                name = profile.get("displayname") if isinstance(profile, dict) else None
                bot_id = signin._ghost_identity(ghost, installation.app_id)[2]
                public.append({"handle": handle, "name": name[:160] if isinstance(name, str) and name.strip()
                               else signin.provider_name(installation), "description": bot_id})
            return {"linked": False, "state": "choose_agent", "choices": public}
        handle = selected or next(iter(choices))
        receipt = _digest(pending["context"], pending["device"], handle)
        signin._bind(installation, grant, login, choices[handle], receipt=receipt)
        _close(grant, pending["attempt"])
        signin.cache.delete(signin._pending_key(installation))
        return signin._public_state(installation)


@serialized_attempt
def choose(installation, data, device):
    """Redeem an opaque choice handle once; a successful retry returns the same DM."""
    from . import bridge_signin as signin
    if installation.app_id not in signin.SELECTABLE_PROVIDERS or not signin.enabled_for(installation):
        raise PermissionDenied(signin.NOT_AVAILABLE)
    if not isinstance(data, dict) or set(data) != {"handle"} or not isinstance(data["handle"], str) or len(data["handle"]) != 64:
        raise ValidationError("Choose a current agent.")
    grant, context = dot_link.current(installation)
    handle = data["handle"]
    pending = signin.cache.get(signin._pending_key(installation))
    if isinstance(pending, dict) and pending.get("signed_in"):
        if pending.get("context") != context or pending.get("device") != device:
            raise PermissionDenied(signin.EXPIRED)
        grant = dot_link.lock_current_grant(grant, context)
        return resolve(installation, pending, grant, selected=handle)
    if pending is not None:
        raise PermissionDenied(signin.EXPIRED)
    previous, state = signin.record(installation)
    if previous and state == "connected" and secrets.compare_digest(
            previous.get("choice_receipt", ""), _digest(context, device, handle)):
        return signin._public_state(installation)
    raise PermissionDenied(signin.EXPIRED)


def _end_claim(claim):
    from . import bridge_signin as signin
    installation = claim.grant.installation
    login = claim.metadata["login"]
    with _account_lock(installation, login):
        # Include this installation's prior successful link and sibling in-flight attempts.
        linked, _ = signin.record(installation)
        siblings = _login_claims(installation, login).exclude(pk=claim.pk)
        if not (linked and linked.get("login") == login) and not siblings.exists() and not signin._bound_elsewhere(
                installation, login=login):
            signin._logout(signin.owner_account(installation), login, installation.app_id)
        _close(claim.grant, claim.metadata["attempt"])


def abandon(installation, pending):
    from . import bridge_signin as signin
    claim = _login_claims(installation, pending["signed_in"]).filter(
        grant__installation_id=installation.pk, metadata__attempt=pending["attempt"]).first()
    if claim:
        _end_claim(claim)
    signin.cache.delete(signin._pending_key(installation))


def drain_abandoned(providers, limit):
    from . import bridge_signin as signin
    enabled = set(providers)
    if not enabled:
        return 0
    expired = _claims().filter(metadata__provider__in=enabled,
                               created_at__lt=timezone.now() - timedelta(seconds=signin.TTL)).order_by("pk")[:limit]
    completed = 0
    for claim in expired:
        with _lock(1112689993, str(claim.grant.installation_id)):
            if not _claims().filter(pk=claim.pk).exists():
                continue
            try:
                _end_claim(claim)
                completed += 1
            except dot_matrix.BridgeUnavailable:
                signin.logger.warning("Bridge session cleanup will retry.")
    return completed


@serialized_attempt
def release(installation, reason):
    from . import bridge_signin as signin
    if not signin.configured(installation.app_id):
        return False
    linked, _ = signin.record(installation)
    if not linked:
        return False
    login = linked["login"]
    with _account_lock(installation, login):
        row = signin._records(installation).filter(event_type=signin.LINKED).order_by("-pk").first()
        claim = runtime.audit(CLAIMED, grant=row.grant, provider=installation.app_id, login=login,
                              attempt=secrets.token_hex(24), reason=reason)
        # Invalidate the binding even when remote logout fails. Only this cleanup
        # record can retain the upstream login, and it is never served to a client.
        runtime.audit(signin.UNLINKED, grant=row.grant, login=login, reason=reason)
        try:
            _end_claim(claim)
        except dot_matrix.BridgeUnavailable:
            return False
        return True
