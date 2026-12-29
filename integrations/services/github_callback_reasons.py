"""A founder comes back from GitHub, and never strands there.

A connection to GitHub starts in MLAI Chat and ends there, whatever happened
on the way: every branch of the GitHub callback and of the Chat browser handoff
returns a 302 back into the app with one typed reason from :data:`REASONS`
(sent as the ``github`` query value on the web, or stored in the journey
attempt on the server, since native links carry no extra keys).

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
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.core import signing
from django.core.cache import cache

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
      (the native parser rejects other keys). The scoped attempt holds the outcome.
    - Web always returns to the configured website page with the company
      and a typed outcome. No caller-provided path or parameters survive.
    """
    from integrations.services.chat_oauth_return import native_chat_connection_return_url, oauth_return_redirect
    from integrations.services.github_connections import is_allowed_return_url
    if reason not in REASONS:
        raise ValueError("Unknown GitHub return reason")
    log_return(organization, reason)
    native = native_chat_connection_return_url(return_url)
    if native and native in {chat_return_url(company_id=company_id, return_to=mode) for mode in _NATIVE_RETURNS}:
        return oauth_return_redirect(native)
    base = ""
    if company_id:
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

    attempt: dict = field(default_factory=dict)
    facts: dict = field(default_factory=dict)

    def redirect(self, reason):
        """Record the result only for this verified actor's current attempt."""
        from website_adapter import trips
        if self.attempt and self.user and self.company:
            from community_chat.startups.oauth_context import valid_chat_oauth_context
            context = self.oauth_state.chat_context
            if not valid_chat_oauth_context(context, self.user.pk):
                from django.http import HttpResponseBadRequest
                return state_expired_redirect() or HttpResponseBadRequest("Start again in MLAI Chat.")
            try:
                trips.ended(self.organization, reason, user=self.user, company_id=self.company.pk,
                            attempt_id=context["attempt_id"], launch_id=context["launch_id"], **self.facts)
            except Exception:
                logger.warning("github_callback_status_unavailable org=%s", self.organization.pk)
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
        organization_id=context.get("organization_id"), organization__domain=oauth_state.domain,
    ).first()
    flow = ChatCallback(oauth_state=oauth_state, user=actor, company=company, organization=organization)
    if company is None:
        flow.response = flow.redirect(STARTUP_CHANGED)
        return flow
    flow.organization = company.organization
    from website_adapter import authority, trips
    from website_adapter.connecting import CantConnect
    try:
        flow.attempt = trips.advance(flow.organization, actor, company.pk, context["chat_session_id"], context, callback=True)
    except CantConnect:
        return _bad_state()
    if not authority.public_url(flow.organization):
        flow.response = flow.redirect(NO_WEBSITE)
    elif request.GET.get("error"):
        error = request.GET.get("error")
        flow.response = flow.redirect(CANCELLED if error == "access_denied" else
                                      UNAVAILABLE if error in ("temporarily_unavailable", "server_error") else AUTHORIZATION_FAILED)
    elif (request.GET.get("setup_action") or "") == "request":
        from integrations.services import github_owner_requests as owner_requests
        try:
            flow.facts = owner_requests.request_facts(flow, request.GET.get("code"))
        except Exception:
            # The owner request happened outside MLAI. Manual recheck stays available.
            logger.warning("github_owner_request_unverified org=%s", flow.organization.pk)
        flow.response = flow.redirect(OWNER_APPROVAL_REQUESTED)
    elif not request.GET.get("code"):
        flow.response = flow.redirect(AUTHORIZATION_FAILED)
    return flow


def transport_reason(exc) -> str:
    """``unavailable`` for a timeout, a dropped connection or a GitHub 5xx/429, else ``authorization_failed``."""
    from integrations import http_client
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(exc, (http_client.exceptions.Timeout, http_client.exceptions.ConnectionError)):
        return UNAVAILABLE
    if type(status) is int and (status == 429 or status >= 500 or status == 403 and (
            response.headers.get("Retry-After") or response.headers.get("X-RateLimit-Remaining") == "0")):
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


def same_repository(connection, repo) -> bool:
    """Whether GitHub's ``repo`` is the connection's repository: by permanent id,
    or by name when either side has no id."""
    repository_id = repo.get("id") if isinstance(repo, dict) else None
    if type(repository_id) is int and connection.repository_id:
        return repository_id == connection.repository_id
    return connection.github_repo.casefold() == str((repo or {}).get("full_name") or "").strip().casefold()
