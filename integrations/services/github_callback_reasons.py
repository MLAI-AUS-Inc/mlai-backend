"""A founder comes back from GitHub, and never strands there.

A connection to GitHub starts in MLAI Chat and ends there, whatever happened
on the way: every branch of the GitHub callback and of the Chat browser handoff
returns a 302 back into the app with one typed reason from :data:`REASONS`
(sent as the ``github`` query value on the web, or stored in the journey
marker on the desktop, whose native link carries no extra keys).

What this module owns:

- :data:`REASONS`, the closed enum (never a ``code`` key);
- the chat-state shape check (:func:`is_chat_shaped_state`), which decodes a
  state without trusting it, only to decide whether a bad state goes to the
  fixed route (:func:`state_expired_redirect`), where Chat can restart the
  connection in one click;
- the redirect builder (:func:`redirect_with_reason`);
- :func:`begin_callback`, which checks a callback before anything is asked of
  GitHub.

Which repository holds the website, and the work on it, is
``website_adapter.back_from_github``.

Nothing from a state that failed validation is ever used: a bad chat-shaped
state goes to :func:`state_expired_redirect`, which carries no company, no
return URL and no ``return_to``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import zlib
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

CONNECTED = "connected"
MULTIPLE_REPOS = "multiple_repos"
NO_REPO = "no_repo"
STATE_EXPIRED = "state_expired"
OWNER_APPROVAL_REQUESTED = "owner_approval_requested"
AUTHORIZATION_FAILED = "authorization_failed"
REPOSITORY_ACCESS = "repository_access"
OWNED_ELSEWHERE = "owned_elsewhere"
NO_WEBSITE = "no_website"
STARTUP_CHANGED = "startup_changed"
CANCELLED = "cancelled"
UNAVAILABLE = "unavailable"

#: The closed set of reasons a GitHub return can carry (contract IF-P1-17).
REASONS = frozenset({
    CONNECTED, MULTIPLE_REPOS, NO_REPO, STATE_EXPIRED, OWNER_APPROVAL_REQUESTED, AUTHORIZATION_FAILED,
    REPOSITORY_ACCESS, OWNED_ELSEWHERE, NO_WEBSITE, STARTUP_CHANGED, CANCELLED, UNAVAILABLE,
})

#: Founder copy for the JSON refusal of a startup without a website (contract section 11.7).
NO_WEBSITE_DETAIL = "Add your website before connecting GitHub."

WEBSITE_PATH = "/my-startup/website"
_NATIVE_RETURNS = frozenset({"mobile", "desktop-dev"})
# Bounds for decoding a state we do not trust yet.
_MAX_STATE_LENGTH = 8192
_MAX_DECODED_BYTES = 65536


def log_return(organization, reason) -> None:
    """The staff-only ``founder_github_callback`` line: ids and enums only."""
    logger.info("founder_github_callback org=%s reason=%s",
                getattr(organization, "pk", None) if organization is not None else None, reason)


# ---------------------------------------------------------------------------
# Untrusted shape checks


def _decode_untrusted(raw, *, max_length=_MAX_STATE_LENGTH):
    """Decode the payload part of a Django signed value without checking it.

    Used only to classify a value; the result is never trusted or used.
    """
    if not isinstance(raw, str) or not raw or len(raw) > max_length:
        return None
    body = raw.split(":", 1)[0]
    compressed = body.startswith(".")
    if compressed:
        body = body[1:]
    try:
        data = signing.b64_decode(body.encode("ascii"))
        if compressed:
            inflater = zlib.decompressobj()
            data = inflater.decompress(data, _MAX_DECODED_BYTES)
            if inflater.unconsumed_tail:
                return None
        payload = json.loads(data.decode("utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def is_chat_shaped_state(raw_state) -> bool:
    """True when ``raw_state`` decodes to the Chat flow's GitHub state structure.

    The Chat flow (``connect_browser``) signs an org-level state that carries a
    ``chat_context`` with the Chat session and company. This check does not
    verify the signature or the age: it only tells a Chat state (which, when
    bad, goes to the fixed route) from everything else. Nothing decoded here is
    used.
    """
    payload = _decode_untrusted(raw_state)
    if payload is None:
        return False
    context = payload.get("chat_context")
    return (payload.get("type") == "org" and isinstance(payload.get("nonce"), str)
            and isinstance(context, dict) and bool(context.get("chat_company_id"))
            and bool(context.get("chat_session_id")))


# ---------------------------------------------------------------------------
# Redirects


def _frontend() -> str:
    return str(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "").rstrip("/")


def website_return_path(company_id) -> str:
    """``/my-startup/website?company_id=<uuid>``: where a Chat flow returns on the web."""
    return WEBSITE_PATH + "?" + urlencode({"company_id": str(company_id)})


def state_expired_redirect():
    """The fixed allowlisted route for a bad Chat state, or None when it cannot be built.

    It carries no company, no return URL and no ``return_to`` from the state:
    the client restarts the connection for its active company.
    """
    from integrations.services.chat_oauth_return import oauth_return_redirect
    from integrations.services.github_connections import is_allowed_return_url
    frontend = _frontend()
    target = f"{frontend}{WEBSITE_PATH}?" + urlencode({"github": STATE_EXPIRED}) if frontend else ""
    if not target or not is_allowed_return_url(target):
        return None
    log_return(None, STATE_EXPIRED)
    return oauth_return_redirect(target)


def _with_reason(url, reason) -> str:
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "github"]
    query.append(("github", reason))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def redirect_with_reason(reason, *, organization, company_id, return_url):
    """A 302 back into the app with ``reason``, used only after the state or ticket validated.

    - Desktop (a native ``mlaichat://connections`` link): today's link, unchanged
      (the native parser rejects other keys), and the reason is stored with
      ``update_marker(org, github_return={"reason", "at"})``.
    - Web: the validated ``return_url`` with ``github=<reason>``; an untrusted or
      missing one falls back to ``/my-startup/website?company_id=<uuid>``.
    """
    from integrations.services.chat_oauth_return import native_chat_connection_return_url, oauth_return_redirect
    from integrations.services.github_connections import is_allowed_return_url
    if reason not in REASONS:
        raise ValueError("Unknown GitHub return reason")
    log_return(organization, reason)
    if organization is not None:
        from website_adapter import trips
        trips.ended(organization, reason)
    native = native_chat_connection_return_url(return_url)
    if native:
        if organization is not None:
            from content_factory.founder_journey_cohort import update_marker
            try:
                update_marker(organization, github_return={"reason": reason, "at": timezone.now().isoformat()})
            except Exception:
                logger.exception("founder_github_return_marker_failed org=%s", getattr(organization, "pk", None))
        return oauth_return_redirect(native)
    base = return_url if return_url and is_allowed_return_url(return_url) else ""
    if not base and company_id:
        candidate = _frontend() + website_return_path(company_id)
        base = candidate if is_allowed_return_url(candidate) else ""
    if not base:
        from integrations.services.github_connections import default_frontend_url
        base = default_frontend_url()
    return oauth_return_redirect(_with_reason(base, reason))


def chat_return_url(*, company_id, return_to) -> str:
    """The return URL a Chat GitHub connection signs into its state.

    The native link for an installed app that asked for it, otherwise the
    website page.
    """
    if return_to in _NATIVE_RETURNS:
        scheme = "mlaichat-dev" if return_to == "desktop-dev" else "mlaichat"
        return f"{scheme}://connections?" + urlencode({"company_id": str(company_id), "provider": "github"})
    return _frontend() + website_return_path(company_id)


# ---------------------------------------------------------------------------
# The callback gate


@dataclass
class ChatCallback:
    """A founder's way back from GitHub. ``response`` set means: return it now."""
    oauth_state: object = None
    user: object = None
    company: object = None
    organization: object = None
    response: object = None

    def installation_failure(self, reason):
        """Keep the missing-installation result for earlier signed callbacks."""
        context = getattr(self.oauth_state, "chat_context", None) or {}
        if reason == UNAVAILABLE and context.get("existing_installation") is not True:
            return NO_REPO
        return reason

    def redirect(self, reason):
        """A 302 with ``reason`` to this flow's validated return."""
        return redirect_with_reason(reason, organization=self.organization,
                                    company_id=getattr(self.company, "pk", None) or self._state_company_id(),
                                    return_url=getattr(self.oauth_state, "return_url", None))

    def _state_company_id(self):
        context = getattr(self.oauth_state, "chat_context", None) or {}
        return context.get("chat_company_id") if isinstance(context, dict) else None


def _used(raw_state) -> bool:
    return bool(cache.get("github-oauth-used:" + hashlib.sha256(raw_state.encode()).hexdigest()))


def _bad_state():
    response = state_expired_redirect()
    return ChatCallback(response=response) if response is not None else None


def begin_callback(request) -> Optional[ChatCallback]:
    """Check a callback of GitHub before anything is asked of GitHub.

    Returns None when it can't have started in Chat: there is no state, or it
    has another shape. Otherwise returns a :class:`ChatCallback`; when its
    ``response`` is set the caller returns it at once (a bad state, a changed
    startup, an owner approval request, a cancelled or failed authorization).
    The state is only consumed once the startup in it was found.
    """
    raw_state = request.GET.get("state")
    if not raw_state or not is_chat_shaped_state(raw_state):
        return None
    from integrations.services.github_connections import (
        GITHUB_OAUTH_STATE_SALT, GITHUB_OAUTH_STATE_TIMEOUT_SECONDS, validate_github_oauth_state,
    )
    try:
        payload = signing.loads(raw_state, salt=GITHUB_OAUTH_STATE_SALT, max_age=GITHUB_OAUTH_STATE_TIMEOUT_SECONDS)
    except (signing.BadSignature, ValueError, TypeError):
        return _bad_state()
    context = payload.get("chat_context") if isinstance(payload, dict) else None
    if not isinstance(context, dict) or payload.get("type") != "org" or _used(raw_state):
        return _bad_state()
    from community_chat.startups.oauth_context import valid_chat_oauth_context
    if not valid_chat_oauth_context(context, context.get("user_id")):
        return _bad_state()
    from organizations.models import Organization
    try:
        organization = Organization.objects.filter(pk=context.get("organization_id")).first() \
            if context.get("organization_id") is not None else None
    except (ValueError, TypeError):
        organization = None
    try:
        oauth_state = validate_github_oauth_state(raw_state)
    except ValueError:
        return _bad_state()
    from django.contrib.auth import get_user_model
    from founder_tools.membership import companies_for_user

    actor = get_user_model().objects.filter(pk=context["user_id"], is_active=True).first()
    company = companies_for_user(actor).filter(
        pk=context["chat_company_id"],
        organization__domain=oauth_state.domain,
    ).first()
    flow = ChatCallback(oauth_state=oauth_state, user=actor, company=company, organization=organization)
    if company is None:
        flow.response = flow.redirect(STARTUP_CHANGED)
        return flow
    flow.organization = company.organization
    if (request.GET.get("setup_action") or "") == "request":
        # Remember who asked, so the owner's approval can connect this founder.
        from integrations.services import github_owner_requests as owner_requests
        if owner_requests.enabled():
            try:
                # The founder's GitHub login lets the owner's approval be matched
                # to this founder (GitHub names them as the requester), and to no one else.
                logins = owner_requests.founder_github_logins(
                    actor, owner_requests.login_from_code(request.GET.get("code")))
                owner_requests.record_request(organization=company.organization, user_id=context["user_id"],
                                              company_id=company.pk, github_logins=logins)
            except Exception:
                logger.exception("github_owner_request_record_failed org=%s",
                                 getattr(company.organization, "pk", None))
        flow.response = flow.redirect(OWNER_APPROVAL_REQUESTED)
    elif not request.GET.get("code"):
        flow.response = flow.redirect(CANCELLED if request.GET.get("error") == "access_denied" else AUTHORIZATION_FAILED)
    return flow


def transport_reason(exc) -> str:
    """``unavailable`` for a timeout, a dropped connection or a GitHub 5xx/429, else ``authorization_failed``."""
    from integrations import http_client
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(exc, (http_client.exceptions.Timeout, http_client.exceptions.ConnectionError)):
        return UNAVAILABLE
    if type(status) is int and (status == 429 or status >= 500):
        return UNAVAILABLE
    if status is None and not isinstance(exc, http_client.exceptions.HTTPError):
        return UNAVAILABLE
    return AUTHORIZATION_FAILED


# ---------------------------------------------------------------------------
# Repository matching and binding


def _normalised(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def domain_name_keys(domain) -> set:
    """Normalised repository names that count as a match for ``domain``.

    The full domain (``banksia.studio`` gives ``banksiastudio``; the hyphenated
    ``banksia-studio`` normalises to the same) and, only for a domain of exactly
    two labels, the first label (``banksia``). ``banksia.com.au`` gives only
    ``banksiacomau``.
    """
    host = str(domain or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return set()
    keys = {_normalised(host), _normalised(host.replace(".", "-"))}
    labels = host.split(".")
    if len(labels) == 2 and labels[0]:
        keys.add(_normalised(labels[0]))
    return {key for key in keys if key}


def push_candidates(repositories) -> list:
    """The repositories the founder may push to (``permissions.push`` or ``permissions.admin``)."""
    candidates = []
    for repo in repositories or []:
        if not isinstance(repo, dict):
            continue
        full_name = str(repo.get("full_name") or "").strip()
        permissions = repo.get("permissions") if isinstance(repo.get("permissions"), dict) else {}
        if full_name and "/" in full_name and (permissions.get("push") is True or permissions.get("admin") is True):
            candidates.append(repo)
    return candidates


def domain_matches(domain, repositories) -> list:
    """The pushable repositories whose name matches ``domain``."""
    keys = domain_name_keys(domain)
    return [repo for repo in push_candidates(repositories)
            if _normalised(str(repo["full_name"]).split("/", 1)[1]) in keys]


def _github_inventory(access_token, path, field):
    """Read the complete authorized list before inferring a repository."""
    from integrations import http_client
    rows = []
    for page in range(1, 11):
        response = http_client.get("https://api.github.com/user/installations" + path,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/vnd.github.v3+json"},
            params={"per_page": 100, "page": page}, timeout=(3, 20))
        response.raise_for_status()
        data = response.json()
        items = data.get(field)
        if not isinstance(items, list) or not all(isinstance(row, dict) for row in items):
            raise ValueError("Incomplete GitHub inventory")
        rows.extend(items)
        total = data.get("total_count", len(rows))
        if total == len(rows):
            return rows
        if not items or total < len(rows):
            break
    raise ValueError("Incomplete GitHub inventory")


def installation_inventory(access_token, installation_id):
    """List the repositories on an installation returned by GitHub."""
    return _github_inventory(access_token, f"/{installation_id}/repositories", "repositories")


def installation_choice(access_token, domain):
    """Resolve a code-only callback without choosing the first matching fork."""
    try:
        installations = _github_inventory(access_token, "", "installations")
        if not installations:
            return None, NO_REPO
        if any(type(row.get("id")) is not int or row["id"] < 1 for row in installations):
            return None, UNAVAILABLE
        if len(installations) == 1:
            # The callback reads and checks this user's repositories next.
            return str(installations[0]["id"]), None
        matches = []
        for installation in installations:
            identifier = str(installation["id"])
            repositories = installation_inventory(access_token, identifier)
            candidates = domain_matches(domain, repositories)
            matches.extend(identifier for _ in candidates)
            if len(matches) > 1:
                return None, MULTIPLE_REPOS
        return (matches[0], None) if matches else (None, MULTIPLE_REPOS)
    except Exception:
        logger.warning("founder_github_installation_lookup_failed")
        return None, UNAVAILABLE


def same_repository(connection, repo) -> bool:
    """Whether GitHub's ``repo`` is the connection's repository: by permanent id,
    or by name when either side has no id."""
    repository_id = repo.get("id") if isinstance(repo, dict) else None
    if type(repository_id) is int and connection.repository_id:
        return repository_id == connection.repository_id
    return connection.github_repo.casefold() == str((repo or {}).get("full_name") or "").strip().casefold()
