"""A key to one founder's repository, for one piece of work.

It opens that repository and no other, for an hour at most, and it is made for one job. Reading what a founder's host
says about our change is only asked for where the founder has allowed it.
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Dict, Mapping, NamedTuple

from django.core.cache import cache
from django.utils.dateparse import parse_datetime

from content_factory.website_models import WebsiteConnection
from integrations import http_client
from integrations.services.github_app import GitHubAppTokenError, github_app_jwt_headers

logger = logging.getLogger(__name__)

_API = "https://api.github.com/app/installations"
_NEEDED = ("contents", "pull_requests")
_WHERE_ALLOWED = ("checks", "statuses", "deployments")
_REMEMBERED = 300           # Seconds, for what a founder allowed. A refusal forgets it.


class NoAccess(Exception):
    """The founder has to connect GitHub again. The words are for our staff."""


class Unavailable(Exception):
    """GitHub or our own key to it does not work now. The founder has nothing to do with it."""


class Key(NamedTuple):
    token: str
    seconds: int
    workflows: bool = False         # It may change what GitHub runs for them as well.


def key_for(connection: WebsiteConnection, *, write: bool, workflows: bool = False) -> Key:
    """Open ``connection``'s repository, to read or also to write. ``workflows``: also what GitHub runs there when somebody
    pushes, where the founder has allowed that. GitHub refuses a change to those files without it."""
    if connection.state in (WebsiteConnection.State.DISCONNECTED, WebsiteConnection.State.REVOKED) or not connection.installation_id.isdigit():
        raise NoAccess(f"The connection is {connection.state} and has installation {connection.installation_id or 'none'}")
    allowed, mode = _allowed(connection.installation_id), "write" if write else "read"
    if missing := [name for name in _NEEDED if allowed.get(name) not in (("write",) if write else ("read", "write"))]:
        forget(connection.installation_id)
        raise NoAccess(f"The installation may not {mode} {' and '.join(missing)}")
    permissions = {**dict.fromkeys(_NEEDED, mode), **{name: "read" for name in _WHERE_ALLOWED if allowed.get(name) in ("read", "write")}}
    if workflows and write and allowed.get("workflows") == "write":
        permissions["workflows"] = "write"
    which = {"repository_ids": [connection.repository_id]} if connection.repository_id else {"repositories": [connection.github_repo.split("/")[-1]]}
    answer = _ask("POST", f"{connection.installation_id}/access_tokens", json={**which, "permissions": permissions})
    if answer.status_code != 201:
        forget(connection.installation_id)
        raise NoAccess(f"GitHub gave no key to {connection.github_repo} ({answer.status_code}): {_said(answer)}")
    made = _read(answer)
    until = parse_datetime(str(made.get("expires_at") or ""))
    if not made.get("token") or until is None:
        raise Unavailable("GitHub's answer could not be read")
    return Key(str(made["token"]), max(60, int((until - datetime.now(timezone.utc)).total_seconds())), "workflows" in permissions)


def _allowed(installation: str) -> Mapping[str, str]:
    """What the founder let the app do, as GitHub says it."""
    name = f"website_adapter:allowed:{installation}"
    if (known := cache.get(name)) is not None:
        return known
    answer = _ask("GET", installation)
    if answer.status_code == 404:
        raise NoAccess("The app is not installed there any more")
    found = _read(answer)
    if found.get("suspended_at"):
        raise NoAccess("The installation is suspended")
    allowed = {str(what): str(how) for what, how in (found.get("permissions") or {}).items()}
    cache.set(name, allowed, _REMEMBERED)
    return allowed


def forget(installation: str) -> None:
    """What the founder allowed is asked again the next time."""
    cache.delete(f"website_adapter:allowed:{installation}")


def _ask(method: str, path: str, **request: Any) -> Any:
    """Ask as the app itself. What is left is an answer about this founder: anything else is our side or GitHub's."""
    try:
        answer = http_client.request(method, f"{_API}/{path}", headers=github_app_jwt_headers(), timeout=(3, 20), **request)
    except (GitHubAppTokenError, OSError) as failed:
        raise Unavailable(type(failed).__name__) from failed
    status = answer.status_code
    slow = status == 429 or status == 403 and (answer.headers.get("Retry-After") or answer.headers.get("X-RateLimit-Remaining") == "0")
    if status == 401 or status >= 500 or slow:
        logger.error("website_adapter_github_unavailable status=%s", status)
        raise Unavailable(f"GitHub answered {status}")
    return answer


def _read(answer: Any) -> Dict[str, Any]:
    try:
        found = answer.json()
    except ValueError:
        found = None
    if not isinstance(found, dict):
        raise Unavailable("GitHub's answer could not be read")
    return found


def _said(answer: Any) -> str:
    try:
        return str(answer.json().get("message") or "")[:300]
    except (ValueError, AttributeError):
        return ""
