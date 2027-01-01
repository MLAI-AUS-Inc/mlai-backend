"""A key to one founder's repository, for one piece of work.

It opens that repository and no other, for an hour at most, and it is made for one job. Reading what a founder's host
says about our change is only asked for where the founder has allowed it. Which repositories there are to choose from is
asked here too, with the founder's own sign-in or with a key that opens none of them.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic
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

    def __init__(self, why: str, missing: Sequence[str] = (), *, reason: str = "repository_access") -> None:
        self.reason = reason
        super().__init__(why)
        self.missing = tuple(missing)


class Unavailable(Exception):
    """GitHub or our own key to it does not work now. The founder has nothing to do with it."""


class Incomplete(Unavailable):
    """The inventory was inconsistent or exceeded the bounded read."""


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
    granted = made.get("permissions")
    expected = {**permissions, "metadata": "read"}
    if (not isinstance(granted, dict) or any(granted.get(k) != mode for k in _NEEDED)
            or any(expected.get(k) != v for k, v in granted.items())):
        raise Unavailable("GitHub did not confirm the requested access")
    projects = made.get("repositories")
    if projects is not None:
        if (not isinstance(projects, list) or len(projects) != 1 or not isinstance(projects[0], dict)
                or connection.repository_id and projects[0].get("id") != connection.repository_id
                or not connection.repository_id and str(projects[0].get("full_name")).casefold() != connection.github_repo.casefold()):
            raise Unavailable("GitHub did not confirm a single project")
    try:
        until = parse_datetime(str(made.get("expires_at") or ""))
    except ValueError:
        until = None
    now = datetime.now(timezone.utc)
    if not isinstance(made.get("token"), str) or not made["token"] or not until or not until.tzinfo or until <= now:
        raise Unavailable("GitHub's answer could not be read")
    return Key(made["token"], int((until - now).total_seconds()), granted.get("workflows") == "write")


def check_write_scope(installation_id) -> None:
    """Confirm a fresh App grant without ever minting a write credential."""
    installation = str(installation_id or "")
    if not installation.isascii() or not installation.isdigit():
        raise NoAccess("Unknown GitHub installation")
    allowed = _allowed(installation, fresh=True)
    missing = [name for name in _NEEDED if allowed.get(name) != "write"]
    if missing:
        raise NoAccess("The GitHub App needs more permissions", missing)


def _allowed(installation: str, *, fresh=False) -> Mapping[str, str]:
    """What the founder let the app do, as GitHub says it."""
    name = f"website_adapter:allowed:{installation}"
    if not fresh and (known := cache.get(name)) is not None:
        return known
    if fresh:
        forget(installation)
    answer = _ask("GET", installation)
    if answer.status_code == 404:
        raise NoAccess("The app is not installed there any more")
    if answer.status_code == 403:
        raise NoAccess("GitHub restricts this installation")
    if answer.status_code != 200:
        raise Unavailable("Could not check this GitHub installation")
    found = _read(answer)
    if not isinstance(found.get("permissions"), dict) or str(found.get("id")) != str(installation):
        raise Unavailable("Could not verify this GitHub installation")
    if found.get("suspended_at"):
        raise NoAccess("The installation is suspended")
    allowed = {str(what): str(how) for what, how in (found.get("permissions") or {}).items()}
    cache.set(name, allowed, _REMEMBERED)
    return allowed


def forget(installation: str) -> None:
    """What the founder allowed is asked again the next time."""
    cache.delete(f"website_adapter:allowed:{installation}")


def installation_of(repository: str, repository_id: int) -> str:
    """The installation that opens this project to our app now, asked as the app itself. After a rename or a move GitHub
    answers 301, and the project's number still finds it. Nobody's own sign-in is part of this answer, so the caller has
    to know who they ask for, and ``may_read`` says whether that person still sees the project."""
    answer = _as_app("GET", f"repos/{repository}/installation")
    if answer.status_code == 301:
        answer = _as_app("GET", f"repositories/{repository_id}/installation")
    if answer.status_code in (403, 404):
        raise NoAccess("The app doesn't reach this project any more")
    if answer.status_code != 200:
        raise Unavailable("Could not find the installation of this project")
    found = _read(answer)
    allowed = found.get("permissions")
    if type(found.get("id")) is not int or found["id"] < 1 or not isinstance(allowed, dict):
        raise Unavailable("Could not verify the installation of this project")
    if found.get("suspended_at"):
        raise NoAccess("The installation is suspended")
    if allowed.get("contents") not in ("read", "write"):
        raise NoAccess("The installation may not read this project", ["contents"])
    return str(found["id"])


def list_key(installation: str) -> str:
    """A key that says which repositories an account let our app see. It opens none of them."""
    answer = _ask("POST", f"{installation}/access_tokens", json={"permissions": {"metadata": "read"}})
    if answer.status_code != 201:
        forget(installation)
        raise NoAccess(f"GitHub gave no list ({answer.status_code}): {_said(answer)}")
    return str(_read(answer).get("token") or "")


@dataclass
class ReadBudget:
    """A single bound across installations, repository pages and permission probes."""

    remaining: int = 24
    deadline: float = field(default_factory=lambda: monotonic() + 20)

    def take(self):
        if self.remaining <= 0 or monotonic() >= self.deadline:
            raise Incomplete("GitHub inventory is incomplete")
        self.remaining -= 1


def as_user(token: str, path: str, *, budget: ReadBudget, **kwargs):
    """Read only from a fixed GitHub API origin. Never follow provider-supplied URLs."""
    budget.take()
    answer = _send("GET", path, _as(token), timeout=(3, 8), **kwargs)
    if answer.status_code != 200:
        reason = {401: "sign_in", 403: "restricted", 404: "missing_scope"}.get(answer.status_code)
        if not reason:
            raise Unavailable("GitHub could not confirm access")
        raise NoAccess("GitHub did not confirm access", reason=reason)
    return answer


def listed(token: str, path: str, name: str, *, budget=None) -> List[Dict[str, Any]]:
    """Require consistent counts, identity and pagination before returning a complete list."""
    budget = budget or ReadBudget()
    found, ids, total = [], set(), None
    for page in range(1, _PAGES + 1):
        answer = as_user(token, path, budget=budget, params={"per_page": 100, "page": page})
        data = _read(answer)
        rows, count = data.get(name), data.get("total_count")
        if not isinstance(rows, list) or len(rows) > 100:
            break
        if count is not None and (type(count) is not int or count < 0):
            break
        if page == 1:
            total = count
        if count != total or total is not None and (total > 100 * _PAGES or len(found) + len(rows) > total):
            break
        for row in rows:
            identifier = row.get("id") if isinstance(row, dict) else None
            if type(identifier) is not int or identifier < 1 or identifier in ids:
                raise Incomplete("GitHub inventory changed while reading it")
            ids.add(identifier)
        found.extend(rows)
        # GitHub may supply a Link header, total_count, or both. Never follow
        # that URL with a credential. Advance on the same fixed endpoint only.
        link = getattr(answer, "headers", {}).get("Link", "")
        more = isinstance(link, str) and ('rel="next"' in link or "rel=next" in link)
        if more and (not rows or total == len(found)):
            break
        if not more and (total == len(found) or total is None and len(rows) < 100):
            return found
        if not rows:
            break
    raise Incomplete("GitHub inventory is incomplete")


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


def may_read(token: str, repository: str, person: str, *, budget: ReadBudget) -> str:
    """The login of the GitHub account with this number, if it may read ``repository`` now. A login can pass to somebody
    else, so the number has to match in both answers."""
    account = _read(as_user(token, f"user/{person}", budget=budget))
    login = account.get("login")
    if str(account.get("id")) != person or not isinstance(login, str) or not login:
        raise NoAccess("GitHub doesn't know this person any more")
    found = _read(as_user(token, f"repos/{repository}/collaborators/{quote(login, safe='')}/permission", budget=budget))
    asked = found.get("user")
    if (not isinstance(asked, dict) or str(asked.get("id")) != person
            or found.get("permission") not in ("admin", "write", "read")):
        raise NoAccess("This person can't read the project any more")
    return login


def _as(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


def _ask(method: str, path: str, **request: Any) -> Any:
    """Ask as the app itself about one installation."""
    return _as_app(method, f"app/installations/{path}", **request)


def _as_app(method: str, path: str, **request: Any) -> Any:
    """Ask as the app itself. What is left is an answer about this founder: anything else is our side or GitHub's."""
    try:
        answer = _send(method, path, github_app_jwt_headers(), **request)
    except GitHubAppTokenError as failed:
        raise Unavailable(type(failed).__name__) from failed
    if answer.status_code == 401:
        logger.error("website_adapter_github_refuses_our_key")
        raise Unavailable("GitHub doesn't take our app's key")
    return answer


def _send(method: str, path: str, headers: Mapping[str, str], **request: Any) -> Any:
    try:
        answer = http_client.request(method, _API + path, headers=headers, timeout=request.pop("timeout", (3, 20)), allow_redirects=False, **request)
    except OSError as failed:
        raise Unavailable(type(failed).__name__) from failed
    status = answer.status_code
    headers = getattr(answer, "headers", {})
    slow = status == 429 or status == 403 and (headers.get("Retry-After") or headers.get("X-RateLimit-Remaining") == "0")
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
