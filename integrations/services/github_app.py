import time
from dataclasses import dataclass, field
from datetime import datetime, timezone as datetime_timezone
from typing import Optional

import jwt
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from integrations import http_client as http_requests


class GitHubAppTokenError(Exception):
    """Raised when an installation token cannot be minted."""

    def __init__(self, *args, status_code=None):
        super().__init__(*args)
        self.status_code = status_code


@dataclass(frozen=True)
class GitHubInstallationToken:
    token: str
    expires_at: Optional[datetime]
    installation_id: str
    repository: str
    permissions: dict[str, str] = field(default_factory=dict)


def _github_app_private_key() -> str:
    raw = str(getattr(settings, "GITHUB_APP_PRIVATE_KEY", "") or "").strip()
    if not raw:
        return ""
    return raw.replace("\\n", "\n")


def github_app_credentials_configured() -> bool:
    return bool(str(getattr(settings, "GITHUB_APP_ID", "") or "").strip() and _github_app_private_key())


def _github_app_jwt() -> str:
    app_id = str(getattr(settings, "GITHUB_APP_ID", "") or "").strip()
    private_key = _github_app_private_key()
    if not app_id or not private_key:
        raise GitHubAppTokenError("GitHub App credentials are not configured.")

    now = int(time.time())
    payload = {
        "iat": now - 60,
        "exp": now + 540,
        "iss": app_id,
    }
    encoded = jwt.encode(payload, private_key, algorithm="RS256")
    return encoded.decode("utf-8") if isinstance(encoded, bytes) else str(encoded)


def github_app_jwt_headers() -> dict[str, str]:
    """The headers of a request that the App itself makes, about its own installations."""
    return {"Authorization": f"Bearer {_github_app_jwt()}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def _cache_key(*, installation_id: str, repository: str, permission_mode: str) -> str:
    return f"github_app_installation_token:{installation_id}:{repository.lower()}:{permission_mode}"


def _parse_expires_at(value) -> Optional[datetime]:
    parsed = parse_datetime(str(value or ""))
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone=datetime_timezone.utc)
    return parsed


def _token_ttl_seconds(expires_at: Optional[datetime]) -> int:
    if expires_at is None:
        return 300
    seconds = int((expires_at - timezone.now()).total_seconds()) - 300
    return max(60, seconds)


def _normalize_permissions(value) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    permissions: dict[str, str] = {}
    for key, permission in value.items():
        key_text = str(key or "").strip()
        permission_text = str(permission or "").strip().lower()
        if key_text and permission_text:
            permissions[key_text] = permission_text
    return permissions


def _credential_permissions_match(permissions, *, mode) -> bool:
    required = {"contents": mode, "pull_requests": mode}
    return (all(permissions.get(key) == value for key, value in required.items())
            and all(key in required or (key == "metadata" and value == "read")
                    for key, value in permissions.items()))


def create_installation_access_token(
    *,
    installation_id: str,
    repository: str,
    permission_mode: str = "write",
    use_cache: bool = True,
    repository_id: Optional[int] = None,
    contents_only: bool = False,
) -> GitHubInstallationToken:
    """Mint a repository token, preferring immutable identity when supplied."""
    normalized_installation_id = str(installation_id or "").strip()
    normalized_repository = str(repository or "").strip()
    if not normalized_installation_id:
        raise GitHubAppTokenError("GitHub installation id is missing.")
    if not normalized_repository or "/" not in normalized_repository:
        raise GitHubAppTokenError("GitHub repository must be owner/repo.")

    mode = "read" if str(permission_mode or "").strip().lower() == "read" else "write"
    key = _cache_key(installation_id=normalized_installation_id, repository=normalized_repository, permission_mode=mode)
    if repository_id is not None:
        if isinstance(repository_id, bool) or not isinstance(repository_id, int) or repository_id < 1:
            raise GitHubAppTokenError("GitHub repository identity must be a positive integer.")
        key = f"{key}:repository-id:{repository_id}"
    if contents_only:
        if mode != "read" or repository_id is None:
            raise GitHubAppTokenError("A contents grant needs one repository ID and read-only access.")
        use_cache = False
    if use_cache:
        cached = cache.get(key)
        permissions = _normalize_permissions(cached.get("permissions")) if isinstance(cached, dict) else {}
        if (isinstance(cached, dict) and cached.get("github_token")
                and _credential_permissions_match(permissions, mode=mode)):
            return GitHubInstallationToken(
                token=str(cached["github_token"]),
                expires_at=_parse_expires_at(cached.get("expires_at")),
                installation_id=normalized_installation_id,
                repository=normalized_repository,
                permissions=permissions,
            )

    _owner, repo_name = normalized_repository.split("/", 1)
    body = {"permissions": {"contents": "read"} if contents_only else {"contents": mode, "pull_requests": mode}}
    if repository_id is not None:
        body["repository_ids"] = [repository_id]
    else:
        body["repositories"] = [repo_name]
    response = http_requests.post(
        f"https://api.github.com/app/installations/{normalized_installation_id}/access_tokens",
        headers=github_app_jwt_headers(),
        json=body, allow_redirects=False,
        timeout=(3, 20),
    )
    if response.status_code not in {200, 201}:
        try:
            error_payload = response.json()
        except (TypeError, ValueError):
            error_payload = {}
        github_message = str(error_payload.get("message") or "").strip()
        github_detail = f" GitHub message: {github_message}" if github_message else ""
        permission_hint = (
            " Ensure the MLAI Tools GitHub App is installed on this repository with "
            "Contents: Read/Write and Pull requests: Read/Write."
            if mode == "write"
            else ""
        )
        raise GitHubAppTokenError(
            f"Could not mint GitHub App installation token for {normalized_repository}: "
            f"GitHub returned {response.status_code}.{github_detail}{permission_hint}",
            status_code=response.status_code,
        )
    try:
        payload = response.json()
    except (TypeError, ValueError) as exc:
        raise GitHubAppTokenError("GitHub returned an invalid installation credential.") from exc
    if not isinstance(payload, dict):
        raise GitHubAppTokenError("GitHub returned an invalid installation credential.")
    token = str(payload.get("token") or "").strip()
    if not token:
        raise GitHubAppTokenError("GitHub App installation token response did not include a token.")
    expires_at = _parse_expires_at(payload.get("expires_at"))
    permissions = _normalize_permissions(payload.get("permissions"))
    if contents_only:
        if (permissions.get("contents") != "read"
                or any(key not in ("contents", "metadata") or value != "read" for key, value in permissions.items())):
            raise GitHubAppTokenError("GitHub could not confirm read-only access.")
        repositories = payload.get("repositories")
        if repositories is not None and (
                not isinstance(repositories, list) or len(repositories) != 1 or not isinstance(repositories[0], dict)
                or repositories[0].get("id") != repository_id):
            raise GitHubAppTokenError("GitHub could not confirm the selected project.")
    if use_cache:
        cache.set(key, {"github_token": token, "permissions": permissions,
                        "expires_at": expires_at.isoformat() if expires_at else None},
                  timeout=_token_ttl_seconds(expires_at))
    return GitHubInstallationToken(
        token=token,
        expires_at=expires_at,
        installation_id=normalized_installation_id,
        repository=normalized_repository,
        permissions=permissions,
    )


def _request_installation_access_token(
    installation_id: str,
    *,
    permissions: Optional[dict] = None,
    repositories: Optional[list] = None,
) -> dict:
    """Mint an installation token via the App JWT and return the raw payload.

    Unlike ``create_installation_access_token`` (which restricts to a single repo
    for write ops), this accepts an optional ``repositories``/``permissions`` scope
    so callers can request an installation-wide, metadata-read token for listing.
    """
    normalized_installation_id = str(installation_id or "").strip()
    if not normalized_installation_id:
        raise GitHubAppTokenError("GitHub installation id is missing.")
    body: dict = {}
    if repositories:
        body["repositories"] = list(repositories)
    if permissions:
        body["permissions"] = dict(permissions)
    response = http_requests.post(
        f"https://api.github.com/app/installations/{normalized_installation_id}/access_tokens",
        headers={
            "Authorization": f"Bearer {_github_app_jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        json=body,
        timeout=(3, 20),
    )
    if response.status_code not in {200, 201}:
        raise GitHubAppTokenError(
            f"Could not mint GitHub App installation token for installation "
            f"{normalized_installation_id}: GitHub returned {response.status_code}."
        )
    payload = response.json()
    if not str(payload.get("token") or "").strip():
        raise GitHubAppTokenError("GitHub App installation token response did not include a token.")
    return payload


def list_installation_repositories_via_app(installation_id: str) -> list[dict]:
    """Every repo an installation can access, using only the App key (no user token).

    Mints a metadata-read installation token spanning all repos in the
    installation, then pages ``/installation/repositories``. Returns raw GitHub
    repo dicts (caller normalizes). Durable: unaffected by an expired user token.
    """
    normalized_installation_id = str(installation_id or "").strip()
    if not normalized_installation_id:
        return []
    payload = _request_installation_access_token(
        normalized_installation_id, permissions={"metadata": "read"}
    )
    token = str(payload.get("token") or "").strip()
    repos: list[dict] = []
    page = 1
    while page <= 20:  # hard cap 20*100 = 2000 repos
        response = http_requests.get(
            f"https://api.github.com/installation/repositories?per_page=100&page={page}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=(3, 20),
        )
        if response.status_code != 200:
            break
        data = response.json() if response.content else {}
        batch = data.get("repositories", []) if isinstance(data, dict) else []
        repos.extend(repo for repo in batch if isinstance(repo, dict))
        if len(batch) < 100:
            break
        page += 1
    return repos


# Liveness classifications for a GitHub App installation. ``DEAD`` is only ever
# returned on a definitive GitHub not-found/gone response; every ambiguous
# signal (suspension, 5xx, network trouble, unconfigured credentials) is
# ``UNKNOWN`` so callers never prune on an inconclusive probe.
INSTALLATION_LIVE = "live"
INSTALLATION_DEAD = "dead"
INSTALLATION_UNKNOWN = "unknown"


def probe_installation_liveness(installation_id: str) -> str:
    """Classify a GitHub App installation as live / dead / unknown.

    Attempts to mint a metadata-read installation token — the minimal
    capability the founder registry needs from an installation, and the same
    call ``list_installation_repositories_via_app`` relies on. GitHub answers
    ``404`` (uninstalled) or ``410`` (gone) for an installation that no longer
    exists, which is the authoritative "this row is stale" signal.

    Returns ``INSTALLATION_LIVE`` on ``200``/``201``, ``INSTALLATION_DEAD`` on
    ``404``/``410`` (the founder uninstalled the App), and
    ``INSTALLATION_UNKNOWN`` for anything else — a suspended installation
    (``403``), a transient ``5xx``, a network failure, or missing App
    credentials. Callers MUST treat ``UNKNOWN`` as "cannot prove stale" and
    leave the row alone.
    """
    normalized_installation_id = str(installation_id or "").strip()
    if not normalized_installation_id:
        return INSTALLATION_UNKNOWN
    if not github_app_credentials_configured():
        return INSTALLATION_UNKNOWN
    try:
        jwt_token = _github_app_jwt()
    except GitHubAppTokenError:
        return INSTALLATION_UNKNOWN

    try:
        response = http_requests.post(
            f"https://api.github.com/app/installations/{normalized_installation_id}/access_tokens",
            headers={
                "Authorization": f"Bearer {jwt_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"permissions": {"metadata": "read"}},
            timeout=(3, 20),
        )
    except Exception:  # noqa: BLE001 - any transport failure is inconclusive
        return INSTALLATION_UNKNOWN

    if response.status_code in (200, 201):
        # This liveness-only credential must not remain active after the probe.
        try:
            credential = response.json().get("token")
            if isinstance(credential, str) and credential:
                http_requests.delete("https://api.github.com/installation/token",
                    headers={"Authorization": f"Bearer {credential}"}, timeout=(3, 8))
        except Exception:
            pass
        return INSTALLATION_LIVE
    if response.status_code in (404, 410):
        return INSTALLATION_DEAD
    return INSTALLATION_UNKNOWN


def list_app_installation_ids() -> Optional[set]:
    """The set of installation ids the *configured* GitHub App currently owns.

    Uses the App JWT to page ``GET /app/installations``. This is the anti-
    footgun for the pruning sweep: a ``404`` on a single installation is
    ambiguous between "the founder uninstalled" and "these credentials
    authenticate as a *different* App than minted this row" (e.g. a staging
    scheduler pointed at the prod DB, or an App migration). Cross-referencing the
    rows we are about to prune against the ids this App actually owns tells the
    two apart.

    Returns a set of string ids on success (possibly empty), or ``None`` when the
    App is unconfigured or the listing could not be retrieved — callers MUST
    treat ``None`` as "cannot confirm ownership", never as "owns nothing".
    """
    if not github_app_credentials_configured():
        return None
    try:
        jwt_token = _github_app_jwt()
    except GitHubAppTokenError:
        return None

    ids: set = set()
    page = 1
    while page <= 20:  # hard cap 20*100 = 2000 installations
        try:
            response = http_requests.get(
                f"https://api.github.com/app/installations?per_page=100&page={page}",
                headers={
                    "Authorization": f"Bearer {jwt_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=(3, 20),
            )
        except Exception:  # noqa: BLE001 - any transport failure is inconclusive
            return None
        if response.status_code != 200:
            return None
        data = response.json() if response.content else []
        batch = data if isinstance(data, list) else []
        for item in batch:
            if isinstance(item, dict) and item.get("id") is not None:
                ids.add(str(item.get("id")))
        if len(batch) < 100:
            break
        page += 1
    return ids
