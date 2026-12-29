"""Muse credential-test OAuth only. No Chat user, membership, device or provider.

Keep every credential and grant in a separate namespace. Only the existing
public client registration, PKCE and scope validation are shared with Chat.
"""
from __future__ import annotations

import base64
import re
import secrets
import time
from dataclasses import dataclass

from django.conf import settings
from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.core.cache import cache
from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import AuthenticationFailed

from . import oauth, private_drafts
from .config import SOCIALS_SCOPE, availability, mlai_url

# Pin the portal's published metadata. Never fetch client-provided URLs.
CLIENT_ID = "https://platform.muse.ai/oauth/client-metadata.json"
CALLBACK = "https://platform.muse.ai/oauth/credential-test/callback"
LOGINS = ("reviewer-a@mlai.example", "reviewer-b@mlai.example")
CODE = "muse_test_code_"
ACCESS = "muse_test_access_"
REFRESH = "muse_test_refresh_"
SESSION_TTL = 86400
# New directory permissions and tools require a separate review.
SCOPES = frozenset({"startup:brief:read", "startup:draft:write", "article:read", "article:draft:write",
                    SOCIALS_SCOPE})
TOOLS = frozenset({"list_startups", "get_startup_account", "get_monthly_update_brief", "get_draft_status",
                   "save_narrative_draft", "list_articles", "get_article_draft", "revise_article_draft",
                   "get_social_calendar", "schedule_social_post"})
_PASSWORD_HASH = re.compile(r"pbkdf2_sha256\$[1-9][0-9]{6}\$[A-Za-z0-9]{20,64}\$[A-Za-z0-9+/]{43}=")


@dataclass(frozen=True)
class SandboxPrincipal:
    """Deliberately lacks a real user or device session."""
    grant: dict


@sensitive_variables()
def _hashes():
    encoded = getattr(settings, "MLAI_MCP_MUSE_REVIEW_PASSWORDS", "")
    if not isinstance(encoded, str) or not 0 < len(encoded) <= 512:
        return ()
    try:
        pair = base64.b64decode(encoded, validate=True).decode("ascii").split(":")
    except (ValueError, UnicodeError):
        return ()
    if len(pair) != 2 or pair[0] == pair[1] or not all(_PASSWORD_HASH.fullmatch(item) for item in pair):
        return ()
    return pair


def client_metadata():
    return {"client_id": CLIENT_ID, "client_name": "Muse", "redirect_uris": [CALLBACK],
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "token_endpoint_auth_method": "none"}


def require_client(client_id, resource):
    """Only an exact public registration for the portal's single test callback."""
    if not _hashes() or resource != mlai_url() or not resource or not availability(resource)[0]:
        raise oauth.OAuthError("invalid_target")
    client = oauth.client_for(client_id)
    if (not (client_id == CLIENT_ID or client_id.startswith("valley_client_"))
            or client.get("client_id") != client_id or client.get("redirect_uris") != [CALLBACK]
            or client.get("token_endpoint_auth_method") != "none"):
        raise oauth.OAuthError("invalid_client")


def intent_for(request_id):
    intent = cache.get(oauth.key("muse-intent", request_id))
    if (not intent or intent.get("requestId") != request_id or intent.get("expiresAt", 0) <= time.time()
            or intent.get("redirect_uri") != CALLBACK):
        raise oauth.OAuthError("invalid_request")
    require_client(intent["client_id"], intent["resource"])
    return intent


@sensitive_variables()
def login_slot(username, password):
    pair = _hashes()
    if not pair or not password or len(password) > 128:
        return None
    slot = LOGINS.index(username) if username in LOGINS else None
    # Unknown identifiers follow the same password verification path.
    if PBKDF2PasswordHasher().verify(password, pair[slot or 0]):
        return slot
    return None


def _version(slot):
    pair = _hashes()
    if not pair or type(slot) is not int or slot not in (0, 1):
        raise oauth.OAuthError("invalid_grant")
    return oauth.digest(pair[slot])


def complete(intent, slot, scopes):
    """Under the intent lock, consume a successful login and explicit consent."""
    if (not set(scopes) <= set(intent["scopes"]) & SCOPES
            or not private_drafts.valid_selection(scopes, directory_socials=True)):
        raise oauth.OAuthError("invalid_scope")
    grant_id = f"muse:{slot}:{secrets.token_urlsafe(32)}"
    grant = {"id": grant_id, "slot": slot, "version": _version(slot), "scopes": sorted(set(scopes)),
             "client_id": intent["client_id"], "resource": intent["resource"], "redirect_uri": CALLBACK,
             "privateDraftsOnly": True, "reviewCalendar": SOCIALS_SCOPE in scopes,
             "expiresAt": int(time.time()) + SESSION_TTL}
    code = CODE + secrets.token_urlsafe(48)
    cache.set(oauth.key("muse-grant", grant_id), grant, timeout=SESSION_TTL)
    cache.set(oauth.key("muse-code", code), {"id": grant_id, "challenge": intent["code_challenge"]},
              timeout=oauth.CODE_TTL)
    cache.delete(oauth.key("muse-intent", intent["requestId"]))
    return oauth.callback_url(intent, code=code)


def _grant(grant_id):
    grant = cache.get(oauth.key("muse-grant", grant_id))
    if (not grant or grant.get("id") != grant_id or grant.get("expiresAt", 0) <= time.time()
            or grant.get("redirect_uri") != CALLBACK or grant.get("privateDraftsOnly") is not True
            or grant.get("version") != _version(grant.get("slot"))
            or not set(grant.get("scopes", ())) <= SCOPES
            or not private_drafts.valid_selection(grant.get("scopes", ()), directory_socials=True)
            or grant.get("reviewCalendar") is not (SOCIALS_SCOPE in grant["scopes"])):
        raise oauth.OAuthError("invalid_grant")
    require_client(grant["client_id"], grant["resource"])
    return grant


def is_exchange(data):
    return (str(data.get("code", "")).startswith(CODE)
            or str(data.get("refresh_token", "")).startswith(REFRESH))


def exchange(data):
    """Single-use codes, rotating refresh tokens and a non-sliding review session."""
    code = data.get("grant_type") == "authorization_code"
    if not code and data.get("grant_type") != "refresh_token":
        raise oauth.OAuthError("unsupported_grant_type")
    raw = str(data.get("code" if code else "refresh_token") or "")
    if not raw.startswith(CODE if code else REFRESH) or data.get("client_secret"):
        raise oauth.OAuthError("invalid_grant")
    record_key = oauth.key("muse-code" if code else "muse-refresh", raw)
    with oauth.lock("muse-exchange", raw):
        record = cache.get(record_key)
        if not record:
            raise oauth.OAuthError("invalid_grant")
        grant = _grant(record["id"])
        if (grant["client_id"] != data.get("client_id")
                or ("resource" in data and oauth.normal_resource(data["resource"]) != grant["resource"])):
            raise oauth.OAuthError("invalid_grant")
        if code:
            if data.get("redirect_uri") != CALLBACK:
                raise oauth.OAuthError("invalid_grant")
            oauth.verify_pkce(data, record["challenge"])
            cache.delete(record_key)
        elif record.get("spent"):
            cache.delete(oauth.key("muse-grant", grant["id"]))
            raise oauth.OAuthError("invalid_grant")
        remaining = max(1, int(grant["expiresAt"] - time.time()))
        if not code:
            cache.set(record_key, {"id": grant["id"], "spent": True}, timeout=remaining)
        access, refresh = ACCESS + secrets.token_urlsafe(48), REFRESH + secrets.token_urlsafe(48)
        ttl = min(remaining, oauth.ACCESS_TTL)
        cache.set(oauth.key("muse-access", access), grant["id"], timeout=ttl)
        cache.set(oauth.key("muse-refresh", refresh), {"id": grant["id"]}, timeout=remaining)
        return {"token_type": "Bearer", "access_token": access, "refresh_token": refresh,
                "expires_in": ttl, "scope": " ".join(grant["scopes"])}


def authenticate(raw, resource):
    try:
        grant_id = cache.get(oauth.key("muse-access", raw))
        if resource == mlai_url() and raw.startswith(ACCESS) and grant_id:
            return SandboxPrincipal(_grant(grant_id))
    except oauth.OAuthError:
        pass
    raise AuthenticationFailed("Reconnect the test account.")


def revoke(raw, client_id):
    if raw.startswith(ACCESS):
        grant_id = cache.get(oauth.key("muse-access", raw))
    else:
        grant_id = cache.get(oauth.key("muse-refresh", raw), {}).get("id")
    if grant_id:
        key = oauth.key("muse-grant", grant_id)
        if cache.get(key, {}).get("client_id") == client_id:
            cache.delete(key)
