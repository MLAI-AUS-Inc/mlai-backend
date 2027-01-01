import secrets
import hashlib
import urllib.parse
from dataclasses import dataclass
from typing import Optional

from django.conf import settings
from django.core import signing
from django.core.cache import cache

from integrations.utils import normalize_domain

GITHUB_APP_SLUG = "mlai-tools"
# A founder may need to sign in, set up two-factor or ask an organisation owner
# on GitHub. The state is single-use, so an hour costs no replay window.
GITHUB_OAUTH_STATE_TIMEOUT_SECONDS = 3600
GITHUB_OAUTH_STATE_SALT = "integrations.github.oauth.state"


@dataclass(frozen=True)
class GitHubOAuthState:
    raw: str
    nonce: str
    slack_user_id: Optional[str]
    domain: Optional[str]
    return_url: Optional[str] = None
    chat_context: Optional[dict] = None


def build_github_oauth_state(
    *,
    domain: Optional[str],
    slack_user_id: str = "",
    return_url: Optional[str] = None,
    chat_context: Optional[dict] = None,
) -> GitHubOAuthState:
    """What GitHub gives back to us untouched: whose trip this is, and where it ends in MLAI Chat."""
    payload = {
        "nonce": secrets.token_urlsafe(16),
        "slack_user_id": (slack_user_id or "").strip() or None,
        "domain": normalize_domain(domain or "") or None,
        "type": "org",
        "return_url": (return_url or "").strip() or None,
        "chat_context": chat_context,
    }
    return _state(signing.dumps(payload, salt=GITHUB_OAUTH_STATE_SALT, compress=True), payload)


def _state(raw: str, payload: dict) -> GitHubOAuthState:
    return GitHubOAuthState(raw=raw, **{name: payload.get(name) for name in ("nonce", "slack_user_id", "domain", "return_url", "chat_context")})


def validate_github_oauth_state(raw_state: str) -> GitHubOAuthState:
    """Read a state of ours, once."""
    try:
        payload = signing.loads(raw_state, salt=GITHUB_OAUTH_STATE_SALT, max_age=GITHUB_OAUTH_STATE_TIMEOUT_SECONDS)
    except (signing.BadSignature, ValueError, TypeError) as exc:
        raise ValueError("Invalid or expired state") from exc
    if not isinstance(payload, dict) or payload.get("type") != "org" or not payload.get("nonce"):
        raise ValueError("Invalid state")
    from community_chat.startups.oauth_context import valid_chat_oauth_context
    context = payload.get("chat_context")
    if not isinstance(context, dict) or not valid_chat_oauth_context(context, context.get("user_id")):
        raise ValueError("Invalid or expired Chat session")
    used_key = "github-oauth-used:" + hashlib.sha256(raw_state.encode()).hexdigest()
    if not cache.add(used_key, True, timeout=GITHUB_OAUTH_STATE_TIMEOUT_SECONDS + 1):
        raise ValueError("OAuth state already used")
    return _state(raw_state, payload)


def existing_installation_authorization_url(raw_state: str) -> str:
    """Renew only the user's grant, keeping the existing GitHub App installation intact."""
    return "https://github.com/login/oauth/authorize?" + urllib.parse.urlencode({
        "client_id": settings.GITHUB_OAUTH_CLIENT_ID, "state": raw_state,
    })


def build_github_installation_url(raw_state: str) -> str:
    install_url = f"https://github.com/apps/{GITHUB_APP_SLUG}/installations/new"
    return install_url + "?" + urllib.parse.urlencode({"state": raw_state})


def _origin_of(url: str) -> Optional[str]:
    """Return the ``scheme://host[:port]`` origin of ``url`` if it is http(s)."""
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def _allowed_frontend_origins() -> set:
    """Origins we are willing to redirect a browser back to after install.

    Sourced from the same allowlist the API already trusts (CORS) plus the
    configured frontend URLs, so adding a new frontend host only needs the
    existing env vars — there is no second list to keep in sync.
    """
    origins = set()
    for origin in getattr(settings, "CORS_ALLOWED_ORIGINS", None) or []:
        normalized = _origin_of(origin)
        if normalized:
            origins.add(normalized)
    for candidate in (
        getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", ""),
        getattr(settings, "CONTENT_FACTORY_FRONTEND_URL", ""),
        getattr(settings, "DEFAULT_FRONTEND_URL", ""),
    ):
        normalized = _origin_of(candidate)
        if normalized:
            origins.add(normalized)
    return origins


def is_allowed_return_url(url: Optional[str]) -> bool:
    """True only for absolute http(s) URLs whose origin we explicitly trust.

    Guards against open-redirect abuse: the ``return_url`` round-trips through
    GitHub as part of ``state``, so it must be re-validated on the way back in.
    """
    from integrations.services.chat_oauth_return import native_chat_connection_return_url
    if native_chat_connection_return_url(url):
        return True
    origin = _origin_of(url or "")
    if not origin:
        return False
    return origin in _allowed_frontend_origins()


def default_frontend_url() -> str:
    return (
        getattr(settings, "CONTENT_FACTORY_FRONTEND_URL", "")
        or getattr(settings, "DEFAULT_FRONTEND_URL", "")
        or "https://mlai.au"
    )


#: GitHub answers this when our own app is set up wrongly. Nobody can sign in then, so asking a person for it helps no one.
_OURS = ("application_suspended", "incorrect_client_credentials", "redirect_uri_mismatch", "unsupported_grant_type")


class SignInEnded(ValueError):
    """GitHub doesn't renew this sign-in any more. Only the person can give us a new one."""


def exchange(code):
    """Exchange a short-lived code once. No credentials are written here."""
    return _granted(code=code)


def renew(refresh_token):
    """A fresh pair for a sign-in that ended. GitHub ends one after eight hours. Its refresh token works once, for six months, and
    the old pair stops with it (docs.github.com, "Refreshing user access tokens"). No credentials are written here."""
    return _granted(grant_type="refresh_token", refresh_token=refresh_token)


def _granted(**asked):
    from datetime import timedelta
    from django.utils import timezone
    from integrations import http_client

    response = http_client.post(
        "https://github.com/login/oauth/access_token",
        headers={"Accept": "application/json"}, allow_redirects=False,
        data={"client_id": settings.GITHUB_OAUTH_CLIENT_ID, "client_secret": settings.GITHUB_OAUTH_CLIENT_SECRET,
              **asked}, timeout=(3, 10))
    response.raise_for_status()
    data = response.json()
    if "refresh_token" in asked and isinstance(data, dict) and data.get("error") and data["error"] not in _OURS:
        raise SignInEnded("GitHub wants this person to sign in again")
    if (not isinstance(data, dict) or data.get("error") or not isinstance(data.get("access_token"), str)
            or not data.get("access_token")):
        raise ValueError("GitHub did not authorise access")
    lifetime = data.get("expires_in")
    if lifetime is not None and (type(lifetime) is not int or not 0 < lifetime <= 365 * 86400):
        raise ValueError("GitHub did not confirm the grant lifetime")
    return {"user_token": data["access_token"], "refresh_token": data.get("refresh_token"),
            "token_expires_at": timezone.now() + timedelta(seconds=lifetime) if lifetime else None, "scopes": []}
