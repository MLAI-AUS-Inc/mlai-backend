"""Server-side proof required before a Chat email code can be issued."""

import hashlib

import requests
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_domain_name
from django.views.decorators.debug import sensitive_variables
from redis.exceptions import RedisError
from rest_framework.exceptions import APIException, PermissionDenied

from core.client_ip import UNKNOWN_CLIENT_IP


EMAIL_CODE_ACTION = "chat_email_code"
_SITEVERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
_TOKEN_LIFETIME_SECONDS = 300


class _Unavailable(APIException):
    status_code = 503
    default_detail = {"error": "turnstile_unavailable"}


def is_configured() -> bool:
    """Require independent keys and exact hostnames for the widget and verifier."""
    if (
        not settings.TURNSTILE_SITE_KEY
        or not settings.TURNSTILE_SECRET
        or settings.TURNSTILE_SITE_KEY == settings.TURNSTILE_SECRET
        or not settings.TURNSTILE_HOSTNAMES
    ):
        return False
    for host in settings.TURNSTILE_HOSTNAMES:
        if host in {"localhost", "127.0.0.1", "::1"}:
            if not settings.DEBUG or settings.IS_PRODUCTION_ENV:
                return False
            continue
        if host.endswith((".localhost", ".")):
            return False
        try:
            validate_domain_name(host)
        except ValidationError:
            return False
    return True


def legacy_native_signin_only(client_id, origin, data) -> bool:
    """Identify the compatibility path. Callers must disable signup on this path."""
    if (
        not settings.COMMUNITY_CHAT_TURNSTILE_LEGACY_NATIVE_SIGNIN
        or "turnstile_supported" in data
        or "turnstile_token" in data
    ):
        return False
    if client_id == "mlai-chat-desktop":
        return origin in {"tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"}
    return client_id in {"mlai-chat-ios", "mlai-chat-android"} and origin == "mlaichat://callback"


@sensitive_variables("token", "payload")
def require_email_code_token(token, remote_ip: str) -> None:
    """Verify a single-use proof before charging any email quota or issuing a code."""
    if not is_configured():
        raise _Unavailable()
    if token is None or token == "":
        raise PermissionDenied({"error": "turnstile_required"})
    if (
        not isinstance(token, str)
        or len(token) > 2048
        or not token.isascii()
        or not token.isprintable()
        or " " in token
    ):
        raise PermissionDenied({"error": "turnstile_invalid"})

    payload = {"secret": settings.TURNSTILE_SECRET, "response": token}
    if remote_ip and remote_ip != UNKNOWN_CLIENT_IP:
        payload["remoteip"] = remote_ip
    try:
        response = requests.post(
            _SITEVERIFY, data=payload, timeout=(2, 4), allow_redirects=False,
        )
        if response.status_code != 200:
            raise _Unavailable()
        result = response.json()
    except (requests.RequestException, ValueError):
        raise _Unavailable() from None
    if not isinstance(result, dict) or not isinstance(result.get("success"), bool):
        raise _Unavailable()
    errors = result.get("error-codes", [])
    if not isinstance(errors, list) or any(
        code in ("internal-error", "missing-input-secret", "invalid-input-secret")
        for code in errors
    ):
        raise _Unavailable()
    if (
        not result["success"]
        or errors
        or result.get("action") != EMAIL_CODE_ACTION
        or result.get("hostname") not in settings.TURNSTILE_HOSTNAMES
    ):
        raise PermissionDenied({"error": "turnstile_invalid"})

    # Siteverify redemption is eventually consistent. Two simultaneous successful
    # replies must still allow only one send, across all clients and recipients.
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    try:
        claimed = cache.add(f"chat:turnstile:{digest}", True, timeout=_TOKEN_LIFETIME_SECONDS)
    except (RedisError, OSError):
        raise _Unavailable() from None
    if not claimed:
        raise PermissionDenied({"error": "turnstile_invalid"})
