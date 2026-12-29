import urllib.parse
import logging
from datetime import timedelta
from typing import Optional, Set
from django.conf import settings
from django.shortcuts import redirect
from django.http import HttpResponseBadRequest, HttpResponse
from django.contrib.auth import login as auth_login
from django.utils import timezone
from core.authentication import CustomJWTAuthentication
from integrations.services.external_connectors import (
    ConnectorConfigurationError,
    ConnectorOAuthError,
    build_authorization_url,
    connector_oauth_state_user_id,
    complete_oauth_callback,
    normalize_provider,
    _save_state,
    _consume_state,
)
from integrations import http_client as requests
from integrations.services.chat_oauth_return import oauth_return_redirect
from integrations.services import connector_returns, slack_chat_setup

TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_OAUTH_STATE_SESSION_KEY = "google_oauth_state"
GOOGLE_OAUTH_NEXT_SESSION_KEY = "google_oauth_next"
GOOGLE_OAUTH_ORG_SESSION_KEY = "google_oauth_org_id"
GOOGLE_OAUTH_SUCCESS_PATH = "/settings?gmail_connected=true"
# Signed short-lived ticket that lets a top-level browser navigation to
# /integrations/connect/google authenticate without an API-host session or JWT
# cookie. Minted inside authenticated API responses (the vibe-marketing
# bootstrap connect URL); without it, a founder whose token cookie has expired
# is bounced to login and the OAuth attempt is silently dropped.
GOOGLE_CONNECT_TICKET_SALT = "integrations.google-connect-ticket"
GOOGLE_CONNECT_TICKET_MAX_AGE_SECONDS = 900
CONNECTOR_TICKET_SALT = "integrations.connector-ticket-v1"

logger = logging.getLogger(__name__)


def mint_google_connect_ticket(user) -> str:
    from django.core import signing

    return signing.dumps({"uid": user.pk}, salt=GOOGLE_CONNECT_TICKET_SALT, compress=True)


def mint_connector_connect_ticket(user, provider: str, *, next_url="", session_id="") -> str:
    """Mint a short-lived, provider-bound ticket for a top-level OAuth navigation."""
    from django.core import signing

    return signing.dumps(
        {"uid": user.pk, "provider": normalize_provider(provider),
         "next": next_url, "slack_session_id": session_id},
        salt=CONNECTOR_TICKET_SALT,
        compress=True,
    )


def _user_from_connect_ticket(ticket: Optional[str]):
    if not ticket:
        return None
    from django.core import signing

    try:
        payload = signing.loads(
            ticket,
            salt=GOOGLE_CONNECT_TICKET_SALT,
            max_age=GOOGLE_CONNECT_TICKET_MAX_AGE_SECONDS,
        )
    except signing.BadSignature:
        return None
    from django.contrib.auth import get_user_model

    return get_user_model().objects.filter(pk=payload.get("uid"), is_active=True).first()


def _user_from_connector_ticket(ticket: Optional[str], provider: str, *, request):
    if not ticket:
        return None
    from django.core import signing

    try:
        payload = signing.loads(
            ticket,
            salt=CONNECTOR_TICKET_SALT,
            max_age=GOOGLE_CONNECT_TICKET_MAX_AGE_SECONDS,
        )
    except signing.BadSignature:
        return None
    if payload.get("provider") != normalize_provider(provider):
        return None
    if provider == "slack":
        destination = payload.get("next")
        if (set(request.GET) != {"ticket", "next"} or not slack_chat_setup.import_options(destination)
                or destination != request.GET.get("next")):
            return None
        request.chat_oauth_context = {
            "flow": slack_chat_setup.FLOW,
            "slack_session_id": payload.get("slack_session_id"),
        }
    from django.contrib.auth import get_user_model

    return get_user_model().objects.filter(pk=payload.get("uid"), is_active=True).first()


def _origin_from_url(url: Optional[str]) -> str:
    if not url:
        return ""
    parsed = urllib.parse.urlparse(str(url).strip())
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def _known_frontend_origins() -> Set[str]:
    origins = {
        origin
        for origin in (
            _origin_from_url(getattr(settings, "MEDHACK_URL", None)),
            _origin_from_url(getattr(settings, "DEFAULT_FRONTEND_URL", None)),
            _origin_from_url(getattr(settings, "ESAFETY_URL", None)),
            _origin_from_url(getattr(settings, "VIBE_RAISING_URL", None)),
            _origin_from_url(getattr(settings, "FOUNDER_TOOLS_URL", None)),
            _origin_from_url(getattr(settings, "CONTENT_FACTORY_FRONTEND_URL", None)),
            _origin_from_url(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", None)),
        )
        if origin
    }
    if origins:
        return origins

    fallback = "http://localhost:5173" if getattr(settings, "DEBUG", False) else "https://mlai.au"
    origin = _origin_from_url(fallback)
    return {origin} if origin else set()


def _normalize_google_next(next_url: Optional[str]) -> Optional[str]:
    from integrations.services.chat_oauth_return import native_chat_connection_return_url, native_chat_startup_return_url
    native_return = native_chat_connection_return_url(next_url) or native_chat_startup_return_url(next_url)
    if native_return:
        return native_return
    if not next_url:
        return None

    normalized = str(next_url).strip()
    if not normalized or normalized.startswith("//"):
        return None

    parsed = urllib.parse.urlparse(normalized)
    if not parsed.scheme and not parsed.netloc:
        return normalized if normalized.startswith("/") else f"/{normalized}"

    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None

    return normalized if _origin_from_url(normalized) in _known_frontend_origins() else None


def _default_google_success_url() -> str:
    for setting_name in ("MEDHACK_URL", "DEFAULT_FRONTEND_URL", "ESAFETY_URL", "VIBE_RAISING_URL"):
        origin = _origin_from_url(getattr(settings, setting_name, None))
        if origin:
            return f"{origin}{GOOGLE_OAUTH_SUCCESS_PATH}"

    fallback = "http://localhost:5173" if getattr(settings, "DEBUG", False) else "https://mlai.au"
    return f"{_origin_from_url(fallback) or fallback.rstrip('/')}{GOOGLE_OAUTH_SUCCESS_PATH}"


def _vibe_raising_frontend_origin() -> str:
    for setting_name in ("VIBE_RAISING_URL", "DEFAULT_FRONTEND_URL"):
        origin = _origin_from_url(getattr(settings, setting_name, None))
        if origin:
            return origin

    return "http://localhost:5173" if getattr(settings, "DEBUG", False) else "https://mlai.au"


def _path_from_frontend_next(next_url: Optional[str]) -> str:
    normalized = _normalize_google_next(next_url) or "/vibe-raising/create-update?email_draft=1"
    parsed = urllib.parse.urlparse(normalized)
    if parsed.scheme and parsed.netloc:
        return parsed.path + (f"?{parsed.query}" if parsed.query else "")
    return normalized if normalized.startswith("/") else f"/{normalized}"


def _vibe_raising_login_url(next_url: Optional[str]) -> str:
    params = urllib.parse.urlencode(
        {
            "app": "vibe-raising",
            "next": _path_from_frontend_next(next_url),
        }
    )
    return f"{_vibe_raising_frontend_origin()}/platform/login?{params}"


def _resolve_google_oauth_user(request):
    user = getattr(request, "user", None)
    if getattr(user, "is_authenticated", False):
        return user

    auth_result = CustomJWTAuthentication().authenticate(request)
    if not auth_result:
        return None

    user, _validated_token = auth_result
    request.user = user
    return user


def _dedupe_scopes(*scope_groups):
    scopes = []
    for scope_group in scope_groups:
        for scope in scope_group or []:
            if scope and scope not in scopes:
                scopes.append(scope)
    return scopes


def _google_oauth_scopes_for_request(request):
    requested_scope = request.GET.get("scope")
    if requested_scope in {"website_baseline", "vibe_marketing_baseline"}:
        identity_scopes = getattr(
            settings,
            "GOOGLE_OAUTH_IDENTITY_SCOPES",
            [
                "openid",
                "https://www.googleapis.com/auth/userinfo.email",
                "https://www.googleapis.com/auth/userinfo.profile",
            ],
        )
        return _dedupe_scopes(identity_scopes, getattr(settings, "GOOGLE_WEBSITE_BASELINE_SCOPES", []))

    return _dedupe_scopes(getattr(settings, "GOOGLE_OAUTH_SCOPES", []))


def _ensure_django_session_for_user(request, user) -> None:
    if str(request.session.get("_auth_user_id") or "") == str(user.pk):
        return

    auth_login(
        request,
        user,
        backend="django.contrib.auth.backends.ModelBackend",
    )


def google_connect(request):
    """
    Initiates the Google OAuth flow.
    """
    user = _resolve_google_oauth_user(request)
    if user is None:
        # Top-level navigation from the frontend carries no Authorization
        # header; a signed ticket in the URL keeps the flow alive when the
        # API-host session/JWT cookie is missing or expired.
        user = _user_from_connect_ticket(request.GET.get("ticket"))
        if user is not None:
            request.user = user
    if user is None:
        return redirect(_vibe_raising_login_url(request.GET.get("next")))

    _ensure_django_session_for_user(request, user)

    # Attach the connection to the founder's chosen startup (?company_id=,
    # validated as their own) or the active one. resolve_connector_organization
    # also creates the org + binding if needed. Carry it through the OAuth
    # round-trip via the session.
    from integrations.services.external_connectors import (
        company_for_user_from_request,
        resolve_connector_organization,
    )

    chat_started = bool(getattr(request, "chat_oauth_context", None))
    company, company_ok = company_for_user_from_request(user, request)
    if not company_ok:
        if chat_started:
            return connector_returns.chat_error_redirect(request.GET.get("next"), connector_returns.FAILED, provider="gmail")
        return HttpResponseBadRequest("Company not found.")

    try:
        organization = resolve_connector_organization(user, company=company)
    except Exception as exc:
        # Do not silently turn a selected startup into an unscoped credential.
        logger.exception("Unable to resolve Google OAuth startup for user %s", user.pk)
        if chat_started:
            return connector_returns.chat_error_redirect(request.GET.get("next"),
                connector_returns.reason_for_exception(exc, at_start=True), provider="gmail", exc=exc)
        return HttpResponseBadRequest("This startup could not be connected. Please try again.")
    if organization is not None:
        request.session[GOOGLE_OAUTH_ORG_SESSION_KEY] = organization.id
    else:
        request.session.pop(GOOGLE_OAUTH_ORG_SESSION_KEY, None)

    next_url = _normalize_google_next(request.GET.get("next"))
    if next_url:
        request.session[GOOGLE_OAUTH_NEXT_SESSION_KEY] = next_url
    else:
        request.session.pop(GOOGLE_OAUTH_NEXT_SESSION_KEY, None)

    from integrations.services.external_connectors import local_redirect_uri_problem
    local_redirect = local_redirect_uri_problem("gmail")
    if local_redirect:
        logger.error("Refusing to start an OAuth connection: %s", local_redirect, extra={"provider": "gmail"})
        if chat_started:
            return connector_returns.chat_error_redirect(request.GET.get("next"), connector_returns.UNAVAILABLE, provider="gmail")
        return HttpResponse("Google sign-in is not available yet. Please try again later.", status=503)

    scopes = _google_oauth_scopes_for_request(request)
    state = _save_state(request, "gmail", next_url or _default_google_success_url(), {
        "organization_id": organization.id if organization else None,
    })
    request.session[GOOGLE_OAUTH_STATE_SESSION_KEY] = state

    params = {
        "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
        "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(scopes),
        "access_type": "offline",
        "prompt": "consent",  # helps ensure refresh_token is returned
        "include_granted_scopes": "true",
        "state": state,
    }

    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)
    return redirect(url)


def google_callback(request):
    """
    Handles the callback from Google.
    """
    # A Chat-started sign-in returns to Chat with a reason on every failure.
    # ?error is read before the one-time state is consumed, so pressing
    # Cancel (and then Back) never shows "Invalid state".
    chat_state = connector_returns.chat_state_payload(request.GET.get("state", ""))
    if chat_state is not None and chat_state.get("provider") != "gmail":
        chat_state = None

    def chat_failure(reason, exc=None):
        return connector_returns.chat_error_redirect(chat_state.get("next"), reason, provider="gmail", exc=exc)

    if chat_state is not None and request.GET.get("error"):
        return chat_failure(connector_returns.provider_error_reason(request.GET.get("error")))

    user = _resolve_google_oauth_user(request)
    user_id = connector_oauth_state_user_id(provider="gmail", state=request.GET.get("state", ""))
    if user_id is not None and str(getattr(user, "pk", "")) != str(user_id):
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        if chat_state is not None:
            return chat_failure(connector_returns.EXPIRED)
        return redirect(_vibe_raising_login_url(None))
    request.user = user

    if request.GET.get("error"):
        return HttpResponseBadRequest(f"OAuth error: {request.GET.get('error')}")

    # 1) Validate state
    state = request.GET.get("state")
    legacy_session_match = bool(state and state == request.session.get(GOOGLE_OAUTH_STATE_SESSION_KEY))
    if legacy_session_match and ":" not in state:
        state_payload = {
            "next": request.session.get(GOOGLE_OAUTH_NEXT_SESSION_KEY),
            "organization_id": request.session.get(GOOGLE_OAUTH_ORG_SESSION_KEY),
        }
    else:
        try:
            state_payload = _consume_state(request, "gmail", state)
        except ConnectorOAuthError as exc:
            if chat_state is not None:
                return chat_failure(connector_returns.EXPIRED, exc)
            return HttpResponseBadRequest("Invalid state. Start again in MLAI Chat.")
    request.session.pop(GOOGLE_OAUTH_STATE_SESSION_KEY, None)
    request.session.pop(GOOGLE_OAUTH_NEXT_SESSION_KEY, None)
    request.session.pop(GOOGLE_OAUTH_ORG_SESSION_KEY, None)
    success_url = _normalize_google_next(state_payload.get("next"))
    org_id = state_payload.get("organization_id")
    from organizations.models import Organization

    organization = Organization.objects.filter(id=org_id).first() if org_id else None
    if org_id and organization is None:
        if chat_state is not None:
            return chat_failure(connector_returns.FAILED)
        return HttpResponseBadRequest("The startup selected for this connection no longer exists.")

    code = request.GET.get("code")
    if not code:
        if chat_state is not None:
            return chat_failure(connector_returns.FAILED)
        return HttpResponseBadRequest("Missing code")

    # 3) Exchange code for tokens
    try:
        token_resp = requests.post(
            TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
                "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
                "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
            timeout=(3, 20),
        )
        token_resp.raise_for_status()
        token_data = token_resp.json()
    except requests.RequestException as exc:
        logger.exception("Failed to exchange Google OAuth code for user %s", user.id)
        if chat_state is not None:
            return chat_failure(connector_returns.FAILED, exc)
        return HttpResponseBadRequest("Failed to exchange Google OAuth code.")

    access_token = token_data.get("access_token")
    if not access_token:
        if chat_state is not None:
            return chat_failure(connector_returns.FAILED)
        return HttpResponseBadRequest("Missing access token in Google OAuth response.")

    # 4) Fetch the user's Google email
    try:
        ui_resp = requests.get(
            USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=(3, 20),
        )
        ui_resp.raise_for_status()
        userinfo = ui_resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.exception("Failed to fetch Google userinfo for user %s", user.id)
        if chat_state is not None:
            return chat_failure(connector_returns.FAILED, exc)
        return HttpResponseBadRequest("Failed to fetch Google account details.")

    from integrations.services.source_accounts import store_google_account
    try:
        if not isinstance(userinfo, dict):
            raise ValueError("Google did not return account details.")
        store_google_account(user=user, organization=organization, userinfo=userinfo, token_data=token_data)
    except ValueError as exc:
        if chat_state is not None:
            return chat_failure(connector_returns.FAILED, exc)
        return HttpResponseBadRequest(str(exc))

    # Redirect to frontend
    return oauth_return_redirect(success_url or _default_google_success_url())


def connector_connect(request, provider):
    """
    Initiates OAuth/consent flows for Vibe Raising data-source connectors.
    Gmail delegates to the existing Google OAuth flow.
    """
    try:
        normalized_provider = normalize_provider(provider)
    except ConnectorConfigurationError as exc:
        return HttpResponseBadRequest(str(exc))

    if normalized_provider == "gmail":
        return google_connect(request)

    ticket = request.GET.get("ticket")
    chat_import = normalized_provider == "slack" and (
        "ticket" in request.GET or slack_chat_setup.import_options(request.GET.get("next"))
    )
    # This handoff may open in a different browser. Never use the ambient
    # website login for a Chat import or replace it with the ticket owner.
    if chat_import:
        user = _user_from_connector_ticket(ticket, normalized_provider, request=request)
        if user is None:
            return oauth_return_redirect(slack_chat_setup.error_url("other"))
        request.user = user
    else:
        user = _resolve_google_oauth_user(request)
        if user is None:
            user = _user_from_connector_ticket(ticket, normalized_provider, request=request)
            if user is not None:
                request.user = user
        if user is None:
            return redirect(_vibe_raising_login_url(request.GET.get("next")))
        _ensure_django_session_for_user(request, user)

    chat_started = bool(getattr(request, "chat_oauth_context", None))
    try:
        return redirect(build_authorization_url(request, normalized_provider))
    except (ConnectorConfigurationError, ConnectorOAuthError, requests.RequestException) as exc:
        if chat_import:
            slack_chat_setup.record_result(user.pk, "other")
            return oauth_return_redirect(slack_chat_setup.error_url("other"))
        if chat_started:
            return connector_returns.chat_error_redirect(request.GET.get("next"),
                connector_returns.reason_for_exception(exc, at_start=True), provider=normalized_provider, exc=exc)
        if isinstance(exc, requests.RequestException):
            logger.exception("Connector start failed", extra={"provider": normalized_provider})
            return HttpResponse("This connection is temporarily unavailable. Please try again.", status=503)
        if isinstance(exc, ConnectorConfigurationError):
            return HttpResponse(str(exc), status=503)
        return HttpResponseBadRequest(str(exc))


def connector_callback(request, provider):
    """
    Handles OAuth/consent callbacks for Vibe Raising data-source connectors.
    Gmail delegates to the existing Google callback.
    """
    try:
        normalized_provider = normalize_provider(provider)
    except ConnectorConfigurationError as exc:
        return HttpResponseBadRequest(str(exc))

    if normalized_provider == "gmail":
        return google_callback(request)

    # A Chat-started connection returns to Chat with a reason on every
    # failure, including the founder pressing Cancel at the provider.
    chat_state = connector_returns.chat_state_payload(request.GET.get("state", ""))
    if chat_state is not None and chat_state.get("provider") != normalized_provider:
        chat_state = None
    if chat_state is not None and request.GET.get("error"):
        return connector_returns.chat_error_redirect(chat_state.get("next"),
            connector_returns.provider_error_reason(request.GET.get("error")), provider=normalized_provider)

    chat_import = normalized_provider == "slack" and slack_chat_setup.import_state(request.GET.get("state"))
    user = None if chat_import else _resolve_google_oauth_user(request)
    user_id = connector_oauth_state_user_id(provider=normalized_provider, state=str(request.GET.get("state") or ""))
    if user_id is not None and str(getattr(user, "pk", "")) != str(user_id):
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        if chat_import:
            return oauth_return_redirect(slack_chat_setup.error_url("other"))
        if chat_state is not None:
            return connector_returns.chat_error_redirect(chat_state.get("next"), connector_returns.EXPIRED,
                provider=normalized_provider)
        return redirect(_vibe_raising_login_url(None))

    request.user = user

    try:
        if chat_import and request.GET.get("error"):
            # Consume a refused signed state too. Do not reflect an arbitrary
            # provider error description or continue with a supplied code.
            _consume_state(request, normalized_provider, str(request.GET.get("state") or ""))
            slack_chat_setup.record_result(user.pk, "other")
            return oauth_return_redirect(slack_chat_setup.error_url("other"))
        return oauth_return_redirect(complete_oauth_callback(request, normalized_provider))
    except (ConnectorOAuthError, ConnectorConfigurationError) as exc:
        if chat_import:
            reason = getattr(exc, "activation_error", "other")
            slack_chat_setup.record_result(user.pk, reason)
            return oauth_return_redirect(slack_chat_setup.error_url(reason))
        if chat_state is not None:
            return connector_returns.chat_error_redirect(chat_state.get("next"),
                connector_returns.reason_for_exception(exc), provider=normalized_provider, exc=exc)
        return HttpResponseBadRequest(str(exc))


def github_callback(request):
    """A founder comes back from GitHub, where they let our app in or only signed in. They started in MLAI Chat, and go
    back there with what came of it (``github_callback_reasons``), whatever happened.

    GitHub sends ``code`` (for the founder's own access), our ``state``, and mostly the ``installation_id``."""
    from content_factory.models import OrganizationContentConfig
    from content_factory.staff_alert_rules import begin_github_callback
    from integrations.services import github_callback_reasons as reasons
    from integrations.services.github_installations import upsert_github_installation
    from website_adapter.back_from_github import came_back, which_account

    flow = begin_github_callback(reasons, request)
    if flow is None:
        return HttpResponseBadRequest("This link to GitHub is no longer valid. Go back to MLAI Chat and start again.")
    if flow.response is not None:
        return flow.response

    # Exchange code for user access token
    try:
        token_resp = requests.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data={"client_id": settings.GITHUB_OAUTH_CLIENT_ID,
                "client_secret": settings.GITHUB_OAUTH_CLIENT_SECRET, "code": request.GET["code"]},
            timeout=(3, 20),
        )
        token_resp.raise_for_status()
        token_data = token_resp.json()
    except requests.RequestException as exc:
        return flow.redirect(reasons.transport_reason(exc))
    access_token = token_data.get("access_token")
    if "error" in token_data or not access_token:
        # Never echo GitHub's error_description back to the founder.
        return flow.redirect(reasons.AUTHORIZATION_FAILED)
    refresh_token = token_data.get("refresh_token")
    expires_in = token_data.get("expires_in")  # seconds until expiry (8 hours = 28800)
    token_expires_at = timezone.now() + timedelta(seconds=expires_in) if expires_in else None

    # Fetch GitHub user info
    try:
        user_resp = requests.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/vnd.github.v3+json"},
            timeout=(3, 20),
        )
        user_resp.raise_for_status()
        github_login = user_resp.json().get("login") or ""
    except requests.RequestException as exc:
        return flow.redirect(reasons.transport_reason(exc))

    installation_id = request.GET.get("installation_id")
    infer_installation = not installation_id
    if infer_installation:
        # GitHub sometimes returns without the installation (an update, or an
        # install that finished elsewhere). Find it from the founder's own
        # installations; GitHub confirms access through the listing below.
        installation_id, reason = reasons.installation_choice(access_token, flow.oauth_state.domain)
        if not installation_id:
            installation_id = which_account(
                flow.organization, flow.user, user_token=access_token, refresh_token=refresh_token,
                token_expires_at=token_expires_at, github_user_name=github_login)
        if not installation_id:
            return flow.redirect(flow.installation_failure(reason))

    # Fetch repositories accessible via this installation
    # This returns only the repos the user selected during installation
    try:
        if infer_installation:
            # A second page can contain another matching repository.
            repos_data = {"repositories": reasons.installation_inventory(access_token, installation_id)}
        else:
            repos_resp = requests.get(
                f"https://api.github.com/user/installations/{installation_id}/repositories",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/vnd.github.v3+json",
                },
                timeout=(3, 20),
            )
            repos_resp.raise_for_status()
            repos_data = repos_resp.json()
        repos = repos_data.get("repositories", [])
        if not isinstance(repos, list):
            return flow.redirect(reasons.REPOSITORY_ACCESS)
    except Exception:
        # The installation ID comes from the callback URL, not signed state.
        # Never persist it unless GitHub confirms this user's access.
        return flow.redirect(reasons.REPOSITORY_ACCESS)

    # Record this installation in the founder-scoped registry so every company of
    # the same founder can list + publish to it (GitHub access is per-founder, not
    # per-startup). Best-effort: never block the callback on registry writes.
    try:
        owner = repos[0].get("owner") if repos and isinstance(repos[0].get("owner"), dict) else {}
        upsert_github_installation(
            user=flow.user,
            installation_id=installation_id,
            account_login=str(owner.get("login") or "").strip() or github_login,
            account_type=str(owner.get("type") or "").strip(),
            github_user_name=github_login,
            user_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=token_expires_at,
            scopes=[],
        )
    except Exception:
        logger.exception(
            "github_installation_registry_upsert_failed installation_id=%s", installation_id
        )

    # A startup's website belongs to the founder who connected it first. Never
    # reveal the other owner to the founder.
    config, _ = OrganizationContentConfig.objects.get_or_create(organization=flow.organization)
    existing_owner, actor = (str(each or "").strip() for each in (config.connected_slack_user_id, flow.oauth_state.slack_user_id))
    if existing_owner and existing_owner != actor:
        logger.warning("github_callback_ownership_denied organization=%s", flow.organization.pk)
        return flow.redirect(reasons.OWNED_ELSEWHERE)
    if actor and not existing_owner:
        config.connected_slack_user_id = actor
        config.save(update_fields=["connected_slack_user_id", "updated_at"])

    # Which repository is theirs, and the work on it.
    try:
        if repos_data.get("total_count", len(repos)) != len(repos):
            # Another website of theirs may be on a page we haven't read.
            repos = reasons.installation_inventory(access_token, installation_id)
        reason = came_back(config, flow.user, repos, installation_id)
    except Exception:
        logger.exception("website_not_connected organization=%s", flow.organization.pk)
        reason = reasons.UNAVAILABLE
    return flow.redirect(reason)
