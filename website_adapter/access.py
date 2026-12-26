"""A key to one founder's repository, for one piece of work.

It opens that repository and no other, for an hour at most, and it is made for one job. Reading what a founder's host
says about our change is only asked for where the founder has allowed it. Which repositories there are to choose from is
asked here too, with the founder's own sign-in or with a key that opens none of them.
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Dict, List, Mapping, NamedTuple, Sequence
from urllib.parse import quote

from django.core.cache import cache
from django.utils.dateparse import parse_datetime

from content_factory.website_models import WebsiteConnection
from integrations import http_client
from integrations.services.github_app import GitHubAppTokenError, github_app_jwt_headers

logger = logging.getLogger(__name__)

_API = "https://api.github.com/"
_PAGES = 10                 # Of a hundred each, and nobody chooses from a longer list.
_NEEDED = ("contents", "pull_requests")
_WHERE_ALLOWED = ("checks", "statuses", "deployments")
_REMEMBERED = 300           # Seconds, for what a founder allowed. A refusal forgets it.


class NoAccess(Exception):
    """The founder has to connect GitHub again. The words are for our staff. ``missing`` is what they haven't allowed us yet, as
    GitHub calls it."""

    def __init__(self, why: str, missing: Sequence[str] = ()) -> None:
        super().__init__(why)
        self.missing = tuple(missing)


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
        raise NoAccess(f"The installation may not {mode} {' and '.join(missing)}", missing)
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


def list_key(installation: str) -> str:
    """A key that says which repositories an account let our app see. It opens none of them."""
    answer = _ask("POST", f"{installation}/access_tokens", json={"permissions": {"metadata": "read"}})
    if answer.status_code != 201:
        forget(installation)
        raise NoAccess(f"GitHub gave no list ({answer.status_code}): {_said(answer)}")
    return str(_read(answer).get("token") or "")


def listed(token: str, path: str, name: str) -> List[Dict[str, Any]]:
    """What GitHub shows whoever ``token`` belongs to: a founder who signed in, or our app in one account."""
    found: List[Dict[str, Any]] = []
    for page in range(1, _PAGES + 1):
        answer = _send("GET", path, _as(token), params={"per_page": 100, "page": page})
        if answer.status_code != 200:
            raise NoAccess(f"GitHub shows nothing at {path} ({answer.status_code}): {_said(answer)}")
        rows = _read(answer).get(name) or []
        found += [each for each in rows if isinstance(each, dict)]
        if len(rows) < 100:
            break
    return found


def first_branch(token: str, repository: str) -> str:
    """The branch that GitHub shows first."""
    answer = _send("GET", f"repos/{repository}", _as(token))
    if answer.status_code != 200:
        raise NoAccess(f"GitHub doesn't show {repository} ({answer.status_code}): {_said(answer)}")
    return str(_read(answer).get("default_branch") or "")


def may_change(token: str, repository: str, login: str) -> bool:
    """Whether GitHub lets this person change what is in ``repository``."""
    answer = _send("GET", f"repos/{repository}/collaborators/{quote(login, safe='')}/permission", _as(token))
    return answer.status_code == 200 and _read(answer).get("permission") in ("admin", "write")


def _as(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


def _ask(method: str, path: str, **request: Any) -> Any:
    """Ask as the app itself. What is left is an answer about this founder: anything else is our side or GitHub's."""
    try:
        answer = _send(method, f"app/installations/{path}", github_app_jwt_headers(), **request)
    except GitHubAppTokenError as failed:
        raise Unavailable(type(failed).__name__) from failed
    if answer.status_code == 401:
        logger.error("website_adapter_github_refuses_our_key")
        raise Unavailable("GitHub doesn't take our app's key")
    return answer


def _send(method: str, path: str, headers: Mapping[str, str], **request: Any) -> Any:
    try:
        answer = http_client.request(method, _API + path, headers=headers, timeout=(3, 20), **request)
    except OSError as failed:
        raise Unavailable(type(failed).__name__) from failed
    status = answer.status_code
    slow = status == 429 or status == 403 and (answer.headers.get("Retry-After") or answer.headers.get("X-RateLimit-Remaining") == "0")
    if status >= 500 or slow:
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
