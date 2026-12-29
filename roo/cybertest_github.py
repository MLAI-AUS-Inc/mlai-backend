"""The founder's existing GitHub connection, lent to the security scanner.

Security and Articles use the same GitHub App (MLAI Tools). A founder who
connected GitHub for Articles already has ``GitHubInstallation`` rows,
so the scanner can list their repositories and read one of them without asking
the founder to connect GitHub a second time.

Only the scanner's service key reaches this, and only for a live MLAI sign-in
grant. Tokens are read-only and scoped to a single repository the founder's
installations can see; they expire within an hour.
"""
import re

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils.crypto import salted_hmac

from integrations.services import github_app
from integrations import http_client
from website_adapter import inventory

from .cybertest_entry import EntryError

MAX_REPOSITORIES = 2000
FULL_NAME = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")


def founder(identity):
    user = get_user_model().objects.filter(pk=identity["user_id"], is_active=True).first()
    if user is None:
        raise EntryError("ACCESS_REVOKED", "Your MLAI account is unavailable. Sign in again.", 401)
    return user


def _visible(identity, *, issuing=False):
    """Pin the displayed identity to the scanner grant and check its current read rights."""
    key = identity["github_selection_key"]
    previous = cache.get(key)
    if issuing and not previous:
        raise EntryError("REPOSITORY_UNAVAILABLE", "Check GitHub access again.", 403)
    found = inventory.saved(founder(identity), expected_id=previous, read_only=True)
    if found.outcome == "unavailable":
        raise EntryError("GITHUB_UNAVAILABLE", "GitHub access could not be confirmed. Please try again.", 503)
    if not found.complete or not found.github_id or not found.login or (previous and previous != found.github_id):
        return None
    if not previous and not cache.add(key, found.github_id, timeout=3600) and cache.get(key) != found.github_id:
        return None
    return found


def _repository(repo):
    repository_id = repo.get("id")
    full_name = str(repo.get("full_name") or "").strip()
    if isinstance(repository_id, bool) or not isinstance(repository_id, int) or repository_id < 1:
        return None
    if not FULL_NAME.match(full_name):
        return None
    return {
        "repository_id": str(repository_id),
        "full_name": full_name,
        "private": bool(repo.get("private")),
        "installation_id": str(repo.get("installationId") or ""),
    }


def _receipt(item, github_id):
    """Only an exact listed project can be exchanged for the scanner's read grant."""
    selection = (github_id, item["installation_id"], item["repository_id"], item["full_name"].casefold())
    return salted_hmac("cybertest-github-selection-v1", repr(selection), algorithm="sha256").hexdigest()


def connection(identity):
    """Who the founder is on GitHub and which repositories they can choose.

    ``connected`` is false when the founder has never connected GitHub (or the
    login is unknown), and the scanner then offers its own Connect GitHub.
    """
    found = _visible(identity)
    if not found:
        return {"connected": False}
    repositories, receipts = [], []
    for repo in found.repositories:
        item = _repository(repo)
        if item:
            receipts.append(_receipt(item, found.github_id))
            repositories.append({key: item[key] for key in ("repository_id", "full_name", "private")})
        if len(repositories) >= MAX_REPOSITORIES:
            break
    cache.set(identity["github_selection_key"] + ":projects", receipts, timeout=3600)
    repositories.sort(key=lambda item: item["full_name"].lower())
    return {
        "connected": True,
        "login": found.login,
        "github_user_id": found.github_id,
        "repositories": repositories,
    }


def read_token(identity, repository_id, full_name):
    """A read-only token for one of the founder's repositories."""
    if not isinstance(repository_id, str) or not repository_id.isdigit() or not isinstance(full_name, str):
        raise EntryError("INVALID_ENTRY", "Choose a repository.")
    found = _visible(identity, issuing=True)
    match = None
    for repo in found.repositories if found else []:
        item = _repository(repo)
        if item and item["repository_id"] == repository_id and item["full_name"].lower() == full_name.lower():
            match = item
            break
    listed = cache.get(identity["github_selection_key"] + ":projects") or []
    if match is None or not match["installation_id"] or _receipt(match, found.github_id) not in listed:
        raise EntryError("REPOSITORY_UNAVAILABLE", "This repository is not available through your GitHub connection.", 403)
    try:
        token = github_app.create_installation_access_token(
            installation_id=match["installation_id"],
            repository=match["full_name"],
            repository_id=int(repository_id),
            permission_mode="read", contents_only=True, use_cache=False,
        )
    except (github_app.GitHubAppTokenError, http_client.RequestException) as exc:
        raise EntryError("GITHUB_UNAVAILABLE", "GitHub access could not be confirmed. Please try again.", 503) from exc
    return {
        "token": token.token,
        "expires_at": token.expires_at.isoformat() if token.expires_at else None,
    }
