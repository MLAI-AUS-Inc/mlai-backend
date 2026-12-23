"""P1.14: GitHub callbacks that never strand a new-journey founder.

With ``MY_STARTUP_GITHUB_CALLBACK_REDIRECTS_ENABLED`` on, a GitHub
connection started from MLAI Chat for a new-journey organisation
(``founder_journey_cohort.is_new_journey``) never ends on a text error page.
Every failure branch of the GitHub callback and of the Chat browser handoff
returns a 302 back into the app with one typed reason from :data:`REASONS`
(sent as the ``github`` query value on the web, or stored in the cohort
marker on the desktop, whose native link carries no extra keys).

What this module owns:

- :data:`REASONS`, the closed enum (never a ``code`` key);
- the chat-state shape check (:func:`is_chat_shaped_state`), which decodes a
  state without trusting it, only to decide whether a bad state goes to the
  fixed route (:func:`state_expired_redirect`) or keeps today's 400;
- the redirect builder (:func:`redirect_with_reason`);
- :func:`begin_callback`, the gate that decides whether a callback takes the
  new-journey path at all;
- the binding helper (:func:`bind_new_journey_repository`), which binds the
  repository that matches the domain (or the only one the founder can push
  to) and starts website preparation.

With ``MY_STARTUP_GITHUB_CALLBACK_RETURN_FOR_ALL_ENABLED`` (a kill switch,
default on) the same typed redirects cover every Chat-started connection,
legacy organisations included, and a bad Chat state or ticket of any cohort
goes to the fixed route so Chat can restart the connection in one click. A
legacy success keeps its return and picker, but first binds and starts setup
when exactly one repository is named like the domain
(:func:`bind_legacy_domain_repository`).

The signed Articles website step is an explicit, separate consent scope
in both cohorts. It permits a first inventory only. A stale callback
cannot replace a saved website or re-enable a disconnected one. The
ordinary redirect switches never widen inventory consent.

Slack and user-level OAuth, missing or non-chat state, and other flows
with both flags off still use the existing callback.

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
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.utils import timezone

from . import github_website_access

logger = logging.getLogger(__name__)

FLAG = "MY_STARTUP_GITHUB_CALLBACK_REDIRECTS_ENABLED"
#: Kill switch (default on): every Chat-started connection, whatever its
#: cohort, returns to Chat with a typed reason instead of a text page.
ALL_CHAT_FLAG = "MY_STARTUP_GITHUB_CALLBACK_RETURN_FOR_ALL_ENABLED"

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
# Bind-time failures worth one fresh installation token before asking again.
REMINT_FAILURES = frozenset({"github_repository_unavailable", "github_access_unverified"})
_TRANSIENT_FAILURES = frozenset({"github_repository_transient", "github_source_transient"})


def redirects_enabled() -> bool:
    """True when ``MY_STARTUP_GITHUB_CALLBACK_REDIRECTS_ENABLED`` is on (code default off)."""
    return bool(getattr(settings, FLAG, False))


def all_chat_returns_enabled() -> bool:
    """True when every Chat-started GitHub connection returns with a typed reason (default on)."""
    return bool(getattr(settings, ALL_CHAT_FLAG, True))


def is_new_journey_organization(organization) -> bool:
    """The cohort gate: the organisation is in the new journey (V2 on, not disabled)."""
    if organization is None or not getattr(organization, "pk", None):
        return False
    from content_factory.founder_journey_cohort import is_new_journey
    return bool(is_new_journey(organization))


def gate_open(organization) -> bool:
    """The flag is on and the organisation is in the new journey."""
    return redirects_enabled() and is_new_journey_organization(organization)


def chat_return_open(organization) -> bool:
    """A Chat-started callback for ``organization`` returns to Chat on every failure.

    True for every organisation while :data:`ALL_CHAT_FLAG` is on, and for a
    new-journey one under the older flag. Binding the domain's repository
    the new-journey way still needs :func:`gate_open`.
    """
    if organization is None or not getattr(organization, "pk", None):
        return False
    return all_chat_returns_enabled() or gate_open(organization)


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
    bad, goes to the fixed route) from every other state (which keeps today's
    400). Nothing decoded here is used.
    """
    payload = _decode_untrusted(raw_state)
    if payload is None:
        return False
    context = payload.get("chat_context")
    return (payload.get("type") == "org" and isinstance(payload.get("nonce"), str)
            and isinstance(context, dict) and bool(context.get("chat_company_id"))
            and bool(context.get("chat_session_id")))


def is_github_chat_ticket(raw_ticket) -> bool:
    """True when a Chat connect ticket decodes (unverified) to a GitHub handoff.

    Like :func:`is_chat_shaped_state`, only a classification: nothing decoded is used.
    """
    payload = _decode_untrusted(raw_ticket)
    return bool(payload and payload.get("provider") == "github" and payload.get("company") and payload.get("session"))


# ---------------------------------------------------------------------------
# Redirects


def _frontend() -> str:
    return str(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "").rstrip("/")


def website_return_path(company_id) -> str:
    """``/my-startup/website?company_id=<uuid>``: where a new-journey Chat flow returns on the web."""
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


def chat_return_url(*, company_id, return_to, editor_return) -> str:
    """The return URL a new-journey Chat GitHub connection signs into its state.

    The native link for the desktop, the owned GitHub editor when the client
    asked for it, and otherwise the website page.
    """
    if return_to in _NATIVE_RETURNS:
        scheme = "mlaichat-dev" if return_to == "desktop-dev" else "mlaichat"
        return f"{scheme}://connections?" + urlencode({"company_id": str(company_id), "provider": "github"})
    if editor_return:
        return _frontend() + editor_return
    return _frontend() + website_return_path(company_id)


def inventory_return(value, company_id):
    """Reconstruct the signed, company-scoped Articles check. Never retain caller URLs."""
    if not value or not company_id or not isinstance(value, str):
        return None
    try:
        UUID(str(company_id))
    except ValueError:
        return None
    path = "/my-startup/onboarding?" + urlencode({"step": "repository", "company_id": str(company_id)})
    return path if value in {path, _frontend() + path} else None


def website_settings_return(value, company_id):
    """``/my-startup/website?company_id=<uuid>`` when ``value`` is exactly that, else None.

    Accepted by ``github_settings_return`` only while the flag is on.
    """
    if not redirects_enabled() or not isinstance(value, str) or len(value) > 2000:
        return None
    try:
        parsed = urlsplit(value)
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        UUID(str(company_id))
    except (ValueError, TypeError):
        return None
    if parsed.scheme or parsed.netloc or parsed.fragment or parsed.path != WEBSITE_PATH:
        return None
    if pairs != [("company_id", str(company_id))]:
        return None
    return website_return_path(company_id)


# ---------------------------------------------------------------------------
# The callback gate


@dataclass
class ChatCallback:
    """A GitHub callback on the new-journey path. ``response`` set means: return it now."""
    oauth_state: object = None
    company: object = None
    organization: object = None
    response: object = None
    #: False for a legacy (or redirect-flag-off) organisation: failures still
    #: return with a reason, but success keeps the legacy return and picker.
    new_journey: bool = True

    @property
    def grant_only(self):
        """A signed removal or move return only verifies provider access."""
        context = getattr(self.oauth_state, "chat_context", None) or {}
        return isinstance(context, dict) and "website_grant" in context

    def installation_failure(self, reason):
        """Keep the missing-installation result for earlier signed callbacks."""
        context = getattr(self.oauth_state, "chat_context", None) or {}
        if reason == UNAVAILABLE and context.get("existing_installation") is not True:
            return NO_REPO
        return reason

    @property
    def inventory_only(self):
        """Only the signed Articles connect opts into checking before preparation."""
        return bool(inventory_return(getattr(self.oauth_state, "return_url", None), self._state_company_id()))

    def redirect(self, reason):
        """A 302 with ``reason`` to this flow's validated return."""
        return redirect_with_reason(reason, organization=self.organization,
                                    company_id=getattr(self.company, "pk", None) or self._state_company_id(),
                                    return_url=getattr(self.oauth_state, "return_url", None))

    def _state_company_id(self):
        context = getattr(self.oauth_state, "chat_context", None) or {}
        return context.get("chat_company_id") if isinstance(context, dict) else None

    def refuse(self, reason, legacy_response):
        """``legacy_response`` is ignored on this path: every failure is a redirect."""
        return self.redirect(reason)


def _used(raw_state) -> bool:
    return bool(cache.get("github-oauth-used:" + hashlib.sha256(raw_state.encode()).hexdigest()))


def bad_state_redirect_applies(raw_state) -> bool:
    """Whether a bad Chat-shaped state goes to the fixed route rather than today's 400.

    Never while V2 is off (the kill switch and the time before launch keep
    today's 400 for everyone). A state whose signature still checks out
    (expired, replayed, or for a revoked Chat session) names its organisation,
    which is read only to keep today's 400 for a legacy organisation; nothing
    else in it is used, and the fixed route carries nothing from it. An
    unsigned or tampered state names no organisation it can be trusted for,
    so it takes the fixed route (contract IF-P1-17).
    """
    if all_chat_returns_enabled():
        # Every Chat-started connection takes the fixed route, which lets
        # Chat restart the connection in one click.
        return True
    from content_factory.founder_journey_cohort import v2_enabled
    if not v2_enabled():
        return False
    from integrations.services.github_connections import GITHUB_OAUTH_STATE_SALT
    try:
        # Signature only: the age is deliberately not checked here.
        payload = signing.loads(raw_state, salt=GITHUB_OAUTH_STATE_SALT)
    except (signing.BadSignature, ValueError, TypeError):
        return True
    context = payload.get("chat_context") if isinstance(payload, dict) else None
    organization_id = context.get("organization_id") if isinstance(context, dict) else None
    if organization_id is None:
        return True
    from organizations.models import Organization
    try:
        organization = Organization.objects.filter(pk=organization_id).first()
    except (ValueError, TypeError):
        return True
    return organization is None or is_new_journey_organization(organization)


def _bad_state(raw_state):
    if not bad_state_redirect_applies(raw_state):
        return None
    response = state_expired_redirect()
    return ChatCallback(response=response) if response is not None else None


def begin_callback(request) -> Optional[ChatCallback]:
    """Decide whether a GitHub callback takes the new-journey path.

    Apart from signed Articles inventory returns, returns None for today's
    path (flag off, no state, a non-chat state, or a
    valid Chat state of a legacy organisation): the caller then runs its
    unchanged code, so those responses stay byte for byte. Otherwise returns
    a :class:`ChatCallback`; when its ``response`` is set the caller returns
    it at once (a bad state, a changed startup, an owner approval request, a
    cancelled or failed authorization).

    The legacy decision is a pure read: the state is only consumed once the
    organisation is known to be new-journey. A bad Chat state takes the fixed
    route only as :func:`bad_state_redirect_applies` decides; otherwise it
    also returns None, and today's code answers its 400.
    """
    redirects = redirects_enabled() or all_chat_returns_enabled()
    raw_state = request.GET.get("state")
    if not raw_state or not is_chat_shaped_state(raw_state):
        return None
    from integrations.services.github_connections import (
        GITHUB_OAUTH_STATE_SALT, GITHUB_OAUTH_STATE_TIMEOUT_SECONDS, validate_github_oauth_state,
    )
    try:
        payload = signing.loads(raw_state, salt=GITHUB_OAUTH_STATE_SALT, max_age=GITHUB_OAUTH_STATE_TIMEOUT_SECONDS)
    except (signing.BadSignature, ValueError, TypeError):
        return _bad_state(raw_state) if redirects else None
    context = payload.get("chat_context") if isinstance(payload, dict) else None
    # A signed inventory handoff never falls through to legacy repository
    # assignment, including when the optional founder redirects are disabled.
    inventory = isinstance(context, dict) and inventory_return(
        payload.get("return_url"), context.get("chat_company_id"))
    grant = isinstance(context, dict) and ("website_grant" in context
        or github_website_access.requested(payload.get("return_url")))
    if not redirects and not inventory and not grant:
        return None
    if not isinstance(context, dict) or payload.get("type") != "org" or _used(raw_state):
        return _bad_state(raw_state)
    from community_chat.startups.oauth_context import valid_chat_oauth_context
    if not valid_chat_oauth_context(context, context.get("user_id")):
        return _bad_state(raw_state)
    from organizations.models import Organization
    try:
        organization = Organization.objects.filter(pk=context.get("organization_id")).first() \
            if context.get("organization_id") is not None else None
    except (ValueError, TypeError):
        organization = None
    if not inventory and not grant and not chat_return_open(organization):
        return None
    try:
        oauth_state = validate_github_oauth_state(raw_state, request=request)
    except ValueError:
        return _bad_state(raw_state)
    from django.contrib.auth import get_user_model
    from founder_tools.membership import companies_for_user

    actor = get_user_model().objects.filter(pk=context["user_id"], is_active=True).first()
    company = companies_for_user(actor).filter(
        pk=context["chat_company_id"],
        organization__domain=oauth_state.domain,
    ).first()
    flow = ChatCallback(oauth_state=oauth_state, company=company, organization=organization,
                        new_journey=gate_open(organization))
    if company is None:
        flow.response = flow.redirect(STARTUP_CHANGED)
        return flow
    flow.organization = company.organization
    if grant:
        expected = github_website_access.scope(oauth_state.return_url, company, actor)
        if not expected or expected != context.get("website_grant"):
            flow.response = flow.redirect(STARTUP_CHANGED)
            return flow
    if (request.GET.get("setup_action") or "") == "request":
        # Remember who asked, so the owner's approval can connect this founder.
        from integrations.services import github_owner_requests as owner_requests
        # Delayed approvals must never trigger a binding or setup. The
        # founder can return and explicitly check their access after approval.
        if not grant and owner_requests.enabled():
            try:
                # The founder's GitHub login lets the owner's approval be matched
                # to this founder (GitHub names them as the requester), and to no one else.
                logins = owner_requests.founder_github_logins(
                    actor, owner_requests.login_from_code(request.GET.get("code")))
                owner_requests.record_request(organization=company.organization, user_id=context["user_id"],
                                              company_id=company.pk, github_logins=logins,
                                              **({"inventory_only": True} if flow.inventory_only else {}))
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


def match_repository(domain, repositories):
    """``(reason, repo)``: the one repository to bind, or why there is none.

    Exactly one candidate whose name matches the domain binds; with no match,
    the only candidate binds. Several candidates without a single match give
    ``multiple_repos``; no candidate gives ``no_repo``.
    """
    candidates = push_candidates(repositories)
    if not candidates:
        return NO_REPO, None
    matches = domain_matches(domain, candidates)
    if len(matches) == 1:
        return CONNECTED, matches[0]
    if not matches and len(candidates) == 1:
        return CONNECTED, candidates[0]
    return MULTIPLE_REPOS, None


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


def repository_owned_elsewhere(organization, repo) -> bool:
    from content_factory.models import OrganizationContentConfig
    from content_factory.website_models import WebsiteConnection
    return (OrganizationContentConfig.objects.filter(github_repo__iexact=repo).exclude(organization=organization).exists()
            or WebsiteConnection.objects.filter(github_repo__iexact=repo, state=WebsiteConnection.State.CONNECTED)
            .exclude(organization=organization).exists())


def same_repository(connection, repo) -> bool:
    """Whether GitHub's ``repo`` is the connection's repository: by permanent id,
    or by name when either side has no id."""
    repository_id = repo.get("id") if isinstance(repo, dict) else None
    if type(repository_id) is int and connection.repository_id:
        return repository_id == connection.repository_id
    return connection.github_repo.casefold() == str((repo or {}).get("full_name") or "").strip().casefold()


def bind_installation_id(user, repo, fallback) -> str:
    """The installation the bind mints its token for: the founder registry's, as
    ``verify_repository_access`` resolves it, else the callback's ``fallback``."""
    from integrations.services.github_installations import installation_for_repo
    try:
        installation = installation_for_repo(user, repo)
    except Exception:
        logger.warning("founder_github_installation_resolve_failed")
        installation = None
    resolved = getattr(installation, "installation_id", None) if installation is not None else None
    return str(resolved or fallback or "")


def remint_installation_token(installation_id, repo) -> bool:
    """Drop the cached read token for ``repo`` and mint a fresh one, once. True when it minted."""
    from integrations.services import github_app
    if not installation_id:
        return False
    try:
        cache.delete(github_app._cache_key(installation_id=str(installation_id), repository=str(repo), permission_mode="read"))
        github_app.create_installation_access_token(installation_id=str(installation_id), repository=str(repo),
                                                    permission_mode="read")
    except Exception:
        logger.warning("founder_github_token_remint_failed installation_id=%s", installation_id)
        return False
    return True


def failure_reason(exc) -> str:
    failure = getattr(exc, "code", "")
    if failure in _TRANSIENT_FAILURES or getattr(exc, "status", None) == 503:
        return UNAVAILABLE
    return REPOSITORY_ACCESS


def bind_new_journey_repository(*, config, user, company, repositories, installation_id) -> str:
    """Bind the domain's repository for a new-journey Chat connection and start setup.

    Returns the reason for the redirect: ``connected`` after a bind (or when
    the current connection already is that repository), ``multiple_repos``,
    ``no_repo``, ``owned_elsewhere``, ``repository_access`` or ``unavailable``.

    Calls ``website_connections.bind_website`` with an empty folder and branch
    (the default branch is inferred from the repository), then
    ``website_prepare.start_prepare``, and records ``ownerClickRequired`` on
    the marker. Before answering ``repository_access`` after
    ``github_repository_unavailable`` or an unverified token, the installation
    token is re-minted once and the bind retried.
    """
    reason, repo = match_repository(config.organization.domain, repositories)
    if repo is None:
        return reason
    return bind_repository(config=config, user=user, company=company, repo=repo,
                           installation_id=installation_id, owner_click=True)


def has_repository_setup(config) -> bool:
    """Whether a legacy organisation already has repository setup a first bind would reset.

    A stored repository, a website connection, saved templates or generated
    components all count. ``bind_website``'s first bind archives templates
    and clears repository-derived setup, so a legacy return only auto-binds
    when there is none of it.
    """
    if config.website_connection_id or str(config.github_repo or "").strip():
        return True
    if any(getattr(config, key, None) for key in ("article_template", "design_guide", "resource_prompt")):
        return True
    from content_factory.models import GeneratedComponent
    return GeneratedComponent.objects.filter(organization_id=config.organization_id).exists()


def bind_legacy_domain_repository(*, config, user, company, repositories, installation_id) -> Optional[str]:
    """A legacy Chat return: bind and start setup only for exactly one domain match.

    The caller checks :func:`has_repository_setup` first (before the callback
    stores a repository): an organisation with setup keeps today's return.

    Returns the bound ``owner/name``, or None when there is no single
    repository named like the domain (or it could not be bound), in which
    case the founder lands on the repository picker as before.
    """
    matches = domain_matches(config.organization.domain, repositories)
    if len(matches) != 1:
        return None
    reason = bind_repository(config=config, user=user, company=company, repo=matches[0],
                             installation_id=installation_id, owner_click=False)
    if reason != CONNECTED:
        log_return(config.organization, reason)
        return None
    config.refresh_from_db()
    return config.website_connection.github_repo if config.website_connection_id else None


def bind_inventory_repository(*, config, user, company, repositories, installation_id, owner_click):
    """Check a unique domain match only. A saved setup or an uncertain match needs the picker."""
    if not push_candidates(repositories):
        return NO_REPO
    matches = domain_matches(config.organization.domain, repositories)
    if len(matches) != 1 or (not config.website_connection_id and has_repository_setup(config)):
        return MULTIPLE_REPOS
    return bind_repository(config=config, user=user, company=company, repo=matches[0],
                           installation_id=installation_id, owner_click=owner_click, inventory_only=True)


def _first_inventory_binding(config, *, user, repo, installation_id):
    """Verify outside the write lock and refuse if the website changed in the meantime."""
    from django.db import transaction
    from organizations.models import Organization
    from content_factory import website_connections

    prepared = website_connections.prepare_website_binding(config, user=user, repo=repo["full_name"])
    if (str(prepared.metadata["installation_id"]) != str(installation_id)
            or (repo.get("id") and repo["id"] != prepared.metadata["repository_id"])):
        return None
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=config.organization_id)
        config.refresh_from_db()
        if has_repository_setup(config):
            return None
        return website_connections.bind_verified_website(config, prepared, user=user)


def bind_repository(*, config, user, company, repo, installation_id, owner_click, inventory_only=False) -> str:
    """Bind ``repo`` (a GitHub repository dict) and start setup; the reason to return with."""
    import website_adapter
    if website_adapter.comes_here(config.website_connection, user):
        from website_adapter.back_from_github import connect
        return connect(config, user, repo, installation_id)
    from content_factory import website_connections
    from content_factory.founder_journey_cohort import update_marker
    from content_factory.website_contract import WebsiteAuthorityError
    organization = config.organization
    full_name = str(repo["full_name"]).strip()
    current = config.website_connection
    if current is not None:
        if inventory_only:
            # A delayed grant cannot undo an intervening change of consent.
            if (current.state == "connected" and same_repository(current, repo)
                    and current.github_repo.casefold() == full_name.casefold()):
                return CONNECTED
            return MULTIPLE_REPOS
        if not same_repository(current, repo) or current.state == "paused":
            # A different or paused website stays as it is; the founder chooses explicitly.
            return MULTIPLE_REPOS
        if current.state == "connected" and current.github_repo.casefold() == full_name.casefold():
            # Already connected under this name: nothing to refresh, so no
            # GitHub round trip that a transient error could turn into a failure.
            _start_prepare(config, company=company, user=user)
            return CONNECTED
        # The same repository, renamed or moved since: refresh its name
        # and access. A connected website keeps its setup; a disconnected or
        # revoked one is reconnected, which the founder asked for by connecting.
        try:
            website_connections.bind_website(config, user=user, repo=full_name, app_root=current.app_root,
                branch=current.branch, site_url=current.site_url, repository_id=current.repository_id,
                reconnect=current.state != "connected",
                expected=website_connections.contract_for(current) if current.state != "connected" else None)
        except WebsiteAuthorityError as exc:
            logger.warning("founder_github_rebind_refused org=%s", organization.pk)
            return failure_reason(exc)
        _start_prepare(config, company=company, user=user)
        return CONNECTED
    if repository_owned_elsewhere(organization, full_name):
        return OWNED_ELSEWHERE
    reminted = False
    while True:
        try:
            if inventory_only:
                bound = _first_inventory_binding(config, user=user, repo=repo, installation_id=installation_id)
                if bound is None:
                    return MULTIPLE_REPOS
            else:
                bound = website_connections.bind_website(config, user=user, repo=full_name, app_root="", branch="")
            break
        except WebsiteAuthorityError as exc:
            if not reminted and getattr(exc, "code", "") in REMINT_FAILURES:
                reminted = True
                # Re-mint the token the retry reads: the installation the bind resolves.
                if remint_installation_token(bind_installation_id(user, full_name, installation_id), full_name):
                    continue
            logger.warning("founder_github_bind_refused org=%s", organization.pk)
            return failure_reason(exc)
    from integrations.services.github_owner_requests import clear_request
    try:
        config.refresh_from_db()
        clear_request(config)
    except Exception:
        logger.exception("github_owner_request_clear_failed org=%s", organization.pk)
    if owner_click:
        try:
            update_marker(organization, owner_click_required=True)
        except Exception:
            logger.exception("founder_github_owner_click_marker_failed org=%s", organization.pk)
    if inventory_only:
        _start_inventory(bound, company=company, user=user)
    else:
        _start_prepare(config, company=company, user=user)
    return CONNECTED


def _start_inventory(website, *, company, user):
    """Use the normal guarded scan endpoint. Preparation and publishing require later actions."""
    from types import SimpleNamespace
    from content_factory.website_connections import contract_for
    from content_factory.vibe_marketing_views import VibeMarketingScanView
    try:
        key = f"articles-inventory:{website.pk}:{website.generation}:{website.configuration_version}"
        data = {**contract_for(website), "company_id": str(company.pk),
                "configuration_revision": website.configuration_version, "scan_purpose": "inventory",
                "article_surface_mode": "not_sure", "auto_setup_preview": False,
                "scaffold_if_missing": False, "force_refresh": False, "idempotency_key": key}
        request = SimpleNamespace(user=user, data=data, method="POST", META={},
                                  query_params={"company_id": str(company.pk)}, headers={"Idempotency-Key": key})
        response = VibeMarketingScanView().post(request)
        if response.status_code >= 400:
            logger.warning("articles_inventory_refused status=%s", response.status_code)
    except Exception:
        # The grant succeeded independently. The client offers Check website when no run exists.
        logger.exception("articles_inventory_start_failed company=%s", company.pk)


def _start_prepare(config, *, company, user) -> None:
    from content_factory import website_prepare
    try:
        config.refresh_from_db()
        operation = website_prepare.start_prepare(config, company_id=company.pk, user=user)
    except Exception:
        # The connection is bound; the website page shows the preparation state.
        logger.exception("founder_github_prepare_start_failed org=%s", config.organization_id)
        return
    try:
        website_prepare.advance_prepare(operation.pk)
    except Exception:
        logger.exception("founder_github_prepare_advance_failed org=%s", config.organization_id)
