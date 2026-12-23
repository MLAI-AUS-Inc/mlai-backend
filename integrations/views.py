import secrets
import urllib.parse
import logging
from datetime import timedelta
from typing import Optional, Set
from django.conf import settings
from django.shortcuts import redirect
from django.http import HttpResponseBadRequest, HttpResponse
from django.contrib.auth import login as auth_login
from django.utils import timezone
from django.utils.html import escape
from core.authentication import CustomJWTAuthentication
from .models import GoogleConnection, UserIntegration
from integrations.services.github_connections import (
    build_github_installation_url,
    build_github_oauth_state,
    build_post_install_redirect_url,
    store_github_oauth_state,
    validate_github_oauth_state,
)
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
from integrations.services import connector_returns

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


def mint_connector_connect_ticket(user, provider: str) -> str:
    """Mint a short-lived, provider-bound ticket for a top-level OAuth navigation."""
    from django.core import signing

    return signing.dumps(
        {"uid": user.pk, "provider": normalize_provider(provider)},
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


def _user_from_connector_ticket(ticket: Optional[str], provider: str):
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

    user = _resolve_google_oauth_user(request)
    if user is None:
        user = _user_from_connector_ticket(request.GET.get("ticket"), normalized_provider)
        if user is not None:
            request.user = user
    if user is None:
        return redirect(_vibe_raising_login_url(request.GET.get("next")))

    _ensure_django_session_for_user(request, user)

    chat_started = bool(getattr(request, "chat_oauth_context", None))
    try:
        return redirect(build_authorization_url(request, normalized_provider))
    except (ConnectorConfigurationError, ConnectorOAuthError, requests.RequestException) as exc:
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

    user = _resolve_google_oauth_user(request)
    user_id = connector_oauth_state_user_id(provider=normalized_provider, state=str(request.GET.get("state") or ""))
    if user_id is not None and str(getattr(user, "pk", "")) != str(user_id):
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        if chat_state is not None:
            return connector_returns.chat_error_redirect(chat_state.get("next"), connector_returns.EXPIRED,
                provider=normalized_provider)
        return redirect(_vibe_raising_login_url(None))

    request.user = user

    try:
        return oauth_return_redirect(complete_oauth_callback(request, normalized_provider))
    except (ConnectorOAuthError, ConnectorConfigurationError) as exc:
        if chat_state is not None:
            return connector_returns.chat_error_redirect(chat_state.get("next"),
                connector_returns.reason_for_exception(exc), provider=normalized_provider, exc=exc)
        return HttpResponseBadRequest(str(exc))


def github_connect(request):
    """
    Initiates GitHub App installation flow.
    Expects 'slack_user_id' in query params to link the token.
    Optional 'domain' param triggers org-level OAuth (preserves domain through callback).

    This uses the GitHub App installation flow which shows the native
    repository selection UI on GitHub's side.
    """
    slack_user_id = request.GET.get('slack_user_id')
    domain = request.GET.get('domain')
    return_url = request.GET.get('return_url')
    if not slack_user_id:
        return HttpResponseBadRequest("Missing slack_user_id")

    if domain:
        oauth_state = build_github_oauth_state(
            domain=domain, slack_user_id=slack_user_id, return_url=return_url
        )
    else:
        job_id = request.GET.get('job_id', '')
        oauth_state = build_github_oauth_state(
            slack_user_id=slack_user_id, job_id=job_id, return_url=return_url
        )

    store_github_oauth_state(oauth_state, request=request)
    return redirect(build_github_installation_url(oauth_state.raw))

def github_callback(request):
    """
    Handles GitHub App installation callback.

    When a user installs the GitHub App, GitHub redirects here with:
    - installation_id: The ID of the GitHub App installation
    - setup_action: "install" or "update"
    - code: Authorization code to exchange for user access token
    - state: Our state parameter with slack_user_id OR domain (for org-level OAuth)

    State formats:
    - User-level: slack_user_id::random_token::job_id (legacy)
    - Org-level: domain::random_token::slack_user_id::org
    """
    code = request.GET.get("code")
    raw_state = request.GET.get("state")
    installation_id = request.GET.get("installation_id")
    setup_action = request.GET.get("setup_action") or "install"

    # A Chat-started connection never ends on a text error page: every failure
    # returns to Chat with a typed reason. `flow` is None for Slack,
    # user-level OAuth and a missing or non-chat state (and for every flow with
    # both callback flags off), which keep today's responses byte for byte.
    from integrations.services import github_callback_reasons
    from content_factory.staff_alert_rules import begin_github_callback
    flow = begin_github_callback(github_callback_reasons, request)
    if flow is not None and flow.response is not None:
        return flow.response

    def refuse(reason, response):
        return response if flow is None else flow.refuse(reason, response)

    if not code:
        return HttpResponseBadRequest("Missing code")

    if not raw_state:
        return HttpResponseBadRequest("Missing state")

    if not installation_id and flow is None:
        return HttpResponseBadRequest("Missing installation_id - this endpoint requires GitHub App installation")

    if flow is not None:
        oauth_state = flow.oauth_state
    else:
        try:
            oauth_state = validate_github_oauth_state(raw_state, request=request)
        except ValueError as exc:
            logger.warning("Rejected GitHub callback state: %s", exc)
            return HttpResponseBadRequest("Invalid or expired state")

    is_org_oauth = oauth_state.is_org_oauth
    slack_user_id = oauth_state.slack_user_id
    job_id = oauth_state.job_id
    normalized_domain = oauth_state.domain
    from django.contrib.auth import get_user_model
    from founder_tools.membership import companies_for_user

    chat_company = None
    chat_user = None
    if oauth_state.chat_context:
        chat_user = get_user_model().objects.filter(pk=oauth_state.chat_context["user_id"], is_active=True).first()
    if flow is not None:
        chat_company = flow.company
    elif oauth_state.chat_context:
        chat_company = companies_for_user(chat_user).filter(
            pk=oauth_state.chat_context["chat_company_id"],
            organization__domain=normalized_domain,
        ).first()
        if chat_company is None:
            return HttpResponseBadRequest("The startup selected for this connection changed. Start again in MLAI Chat.")

    # Exchange code for user access token
    try:
        token_resp = requests.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data={"client_id": settings.GITHUB_OAUTH_CLIENT_ID,
                "client_secret": settings.GITHUB_OAUTH_CLIENT_SECRET, "code": code},
            timeout=(3, 20),
        )
        token_resp.raise_for_status()
        token_data = token_resp.json()
    except requests.RequestException as exc:
        return refuse(github_callback_reasons.transport_reason(exc),
                      HttpResponseBadRequest("GitHub could not complete authorization. Please connect again."))

    if "error" in token_data:
        if flow is not None:
            # Never echo GitHub's error_description back to the founder.
            return flow.redirect(github_callback_reasons.AUTHORIZATION_FAILED)
        return HttpResponseBadRequest(f"GitHub Error: {token_data.get('error_description')}")

    access_token = token_data.get("access_token")
    if not access_token:
        return refuse(github_callback_reasons.AUTHORIZATION_FAILED,
                      HttpResponseBadRequest("GitHub did not return an access token. Please connect again."))
    refresh_token = token_data.get("refresh_token")
    expires_in = token_data.get("expires_in")  # seconds until expiry (8 hours = 28800)

    # Calculate token expiry time
    token_expires_at = None
    if expires_in:
        token_expires_at = timezone.now() + timedelta(seconds=expires_in)
    
    # Fetch GitHub user info
    try:
        user_resp = requests.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/vnd.github.v3+json"},
            timeout=(3, 20),
        )
        user_resp.raise_for_status()
        github_user = user_resp.json()
    except requests.RequestException as exc:
        return refuse(github_callback_reasons.transport_reason(exc),
                      HttpResponseBadRequest("GitHub account details could not be verified. Please connect again."))
    github_login = github_user.get("login")

    infer_installation = flow is not None and not installation_id
    if infer_installation:
        # GitHub sometimes returns without the installation (an update, or an
        # install that finished elsewhere). Find it from the founder's own
        # installations; GitHub confirms access through the listing below.
        installation_id, reason = github_callback_reasons.installation_choice(access_token, normalized_domain)
        if not installation_id and chat_company is not None and not flow.grant_only:
            from website_adapter.back_from_github import which_account
            installation_id = which_account(
                chat_company.organization, chat_user, user_token=access_token, refresh_token=refresh_token,
                token_expires_at=token_expires_at, github_user_name=github_login or "")
        if not installation_id:
            return flow.redirect(flow.installation_failure(reason))

    # Fetch repositories accessible via this installation
    # This returns only the repos the user selected during installation
    try:
        if infer_installation:
            # A second page can contain another matching repository.
            repos_data = {"repositories": github_callback_reasons.installation_inventory(access_token, installation_id)}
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
            return refuse(github_callback_reasons.REPOSITORY_ACCESS,
                          HttpResponseBadRequest("GitHub repository access could not be verified. Please connect again."))
    except Exception:
        # The installation ID comes from the callback URL, not signed state.
        # Never persist it unless GitHub confirms this user's access.
        return refuse(github_callback_reasons.REPOSITORY_ACCESS,
                      HttpResponseBadRequest("GitHub repository access could not be verified. Please connect again."))

    if flow is not None and flow.grant_only:
        from integrations.services.github_website_access import finish
        try:
            reason = finish(flow, chat_user, installation_id, repos, github_login)
        except Exception:
            logger.exception("github_review_access_failed")
            reason = github_callback_reasons.UNAVAILABLE
        return flow.redirect(reason)

    repo_names = [str(repo.get("full_name") or "").strip() for repo in repos if repo.get("full_name")]
    selected_repo = repo_names[0] if len(repo_names) == 1 else None

    # Record this installation in the founder-scoped registry so every company of
    # the same founder can list + publish to it (GitHub access is per-founder, not
    # per-startup). Best-effort — never block the OAuth callback on registry writes.
    try:
        from integrations.services.github_installations import (
            resolve_user_for_actor_id,
            upsert_github_installation,
        )

        registry_user = resolve_user_for_actor_id(slack_user_id)
        registry_account_login = ""
        registry_account_type = ""
        if repos:
            first_owner = repos[0].get("owner") if isinstance(repos[0].get("owner"), dict) else {}
            registry_account_login = str(first_owner.get("login") or "").strip()
            registry_account_type = str(first_owner.get("type") or "").strip()
        upsert_github_installation(
            user=registry_user,
            installation_id=installation_id,
            account_login=registry_account_login or github_login or "",
            account_type=registry_account_type,
            github_user_name=github_login or "",
            user_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=token_expires_at,
            scopes=[],
        )
    except Exception:
        logger.exception(
            "github_installation_registry_upsert_failed installation_id=%s", installation_id
        )

    retried = False
    # A legacy Chat return may bind the domain's repository only for an
    # organisation with no repository setup yet; set below, before this
    # callback stores a repository.
    legacy_auto_bind_allowed = False
    if is_org_oauth:
        # ====== ORG-LEVEL OAUTH ======
        # Store credentials in OrganizationContentConfig for the domain
        from organizations.models import Organization
        from content_factory.models import OrganizationContentConfig

        if not normalized_domain:
            return refuse(github_callback_reasons.NO_WEBSITE, HttpResponseBadRequest("Missing domain in state"))

        # Get or create organization
        if chat_company:
            org = chat_company.organization
        else:
            org, _ = Organization.objects.get_or_create(
                domain=normalized_domain, defaults={'name': normalized_domain}
            )

        # Get or create config and update GitHub credentials
        config, _ = OrganizationContentConfig.objects.get_or_create(organization=org)

        # Authorization gate: the OAuth-initiation endpoint (github_connect) is
        # unauthenticated and trusts the caller-supplied `domain`/`slack_user_id`.
        # The signed state only guarantees integrity through the redirect, not
        # that this actor is entitled to bind credentials for this org. Refuse to
        # overwrite an org already owned by a *different* founder -- otherwise
        # anyone can rebind a victim org's GitHub token/repo to their own
        # installation. First-connect (unowned org) is still permitted, matching
        # the authenticated connect path (allow_unowned=True).
        existing_owner = str(config.connected_slack_user_id or "").strip()
        incoming_actor = str(slack_user_id or "").strip()
        if existing_owner and existing_owner != incoming_actor:
            logger.warning(
                "github_callback_ownership_denied domain=%s existing_owner=%s incoming_actor=%s",
                normalized_domain, existing_owner, incoming_actor,
            )
            # Never reveal the other owner to the founder.
            return refuse(github_callback_reasons.OWNED_ELSEWHERE, HttpResponse(
                "This organization's GitHub connection is owned by another account.",
                status=403,
            ))

        previous_repo = str(config.github_repo or "").strip()
        if flow is not None and not flow.new_journey:
            legacy_auto_bind_allowed = not github_callback_reasons.has_repository_setup(config)
        if not selected_repo and len(repo_names) > 1 and previous_repo:
            selected_repo = next(
                (repo_name for repo_name in repo_names if repo_name.casefold() == previous_repo.casefold()),
                None,
            )
        # Only bind a repository GitHub confirmed belongs to this installation.
        # Preserving an unmatched preselection creates an invalid
        # repo/installation tuple that later fails token minting with HTTP 422.
        repo_to_store = selected_repo

        config.github_token_encrypted = access_token
        config.github_refresh_token_encrypted = refresh_token
        config.github_token_expires_at = token_expires_at
        config.github_user_name = github_login
        config.connected_slack_user_id = slack_user_id or config.connected_slack_user_id
        # OAuth refresh cannot select a repository or revive website consent.
        if not config.website_connection_id and flow and flow.inventory_only:
            if not previous_repo:
                config.github_installation_id = installation_id
        elif not config.website_connection_id:
            # A new-journey Chat flow saves a repository only through its bind
            # below (push access, the domain match, the ownership check).
            config.github_repo = repo_to_store if repo_to_store and (flow is None or not flow.new_journey) else None
            config.github_installation_id = installation_id
        config.github_scopes = []
        if flow and flow.inventory_only:
            # Do not write an old snapshot of website consent over simultaneous
            # user actions while exchanging OAuth credentials.
            credentials = ["github_token_encrypted", "github_refresh_token_encrypted",
                           "github_token_expires_at", "github_user_name", "github_scopes",
                           "connected_slack_user_id", "updated_at"]
            if not config.website_connection_id and not previous_repo:
                credentials.append("github_installation_id")
            config.save(update_fields=credentials)
            config.refresh_from_db()
        else:
            config.save()

        logger.info(
            "Org-level GitHub %s for %s: repo=%s, user=%s",
            setup_action,
            normalized_domain,
            repo_to_store,
            github_login,
        )

        # Also update UserIntegration if slack_user_id provided.
        # IMPORTANT: For org-level OAuth, tokens belong on OrganizationContentConfig (per-domain).
        # We must NOT overwrite UserIntegration's token/repo — that would break multi-domain
        # support by clobbering the user's existing credentials with a different domain's token.
        if slack_user_id:
            existing_integration = UserIntegration.objects.filter(slack_user_id=slack_user_id).first()
            if not existing_integration:
                # No existing integration — create one with this repo+token as the default.
                # This is the user's first GitHub connection, so it becomes their default.
                UserIntegration.objects.create(
                    slack_user_id=slack_user_id,
                    github_access_token=access_token,
                    github_refresh_token=refresh_token,
                    github_token_expires_at=token_expires_at,
                    github_user_name=github_login,
                    github_repo=None if flow and flow.inventory_only else selected_repo,
                    github_installation_id=installation_id,
                    github_scopes=[],
                )
            # Existing legacy defaults are intentionally left untouched. The new
            # installation is already stored in the founder-scoped registry above;
            # mixing its id/user with an older token and repo would make that row
            # unusable for both installations.

        # Notify via Slack and auto-trigger scan only when the installation is bound to one repo.
        if slack_user_id and selected_repo and not chat_company:
            try:
                from integrations.services.slack import SlackService
                SlackService.send_dm(
                    slack_user_id,
                    f"✅ GitHub connected for *{normalized_domain}*! Repository `{selected_repo}` is now linked.\n\n🔍 Starting automatic scan..."
                )
            except Exception as e:
                logger.warning(f"Failed to send Slack notification: {e}")

            # Auto-trigger scan with domain context
            try:
                from integrations.services.github import trigger_scan_async
                trigger_scan_async(slack_user_id, domain=normalized_domain)
            except Exception as e:
                logger.warning(f"Failed to auto-trigger scan for {normalized_domain}: {e}")
        elif slack_user_id and not chat_company:
            try:
                from integrations.services.slack import SlackService
                SlackService.send_dm(
                    slack_user_id,
                    (
                        f"⚠️ GitHub connected for *{normalized_domain}*, but Roo needs exactly one repository selected "
                        "for this domain. Update the installation and select a single repo, then reconnect."
                    ),
                )
            except Exception as e:
                logger.warning(f"Failed to send GitHub repo-selection warning: {e}")

    else:
        # ====== USER-LEVEL OAUTH (Legacy) ======
        # Store in UserIntegration
        UserIntegration.objects.update_or_create(
            slack_user_id=slack_user_id,
            defaults={
                "github_access_token": access_token,
                "github_refresh_token": refresh_token,
                "github_token_expires_at": token_expires_at,
                "github_user_name": github_login,
                "github_repo": selected_repo,
                "github_installation_id": installation_id,
                "github_scopes": [],  # GitHub Apps use permissions, not scopes
            }
        )

        # Trigger background scan if repo is selected
        if selected_repo:
            from integrations.services.github import trigger_scan_async
            trigger_scan_async(slack_user_id)

        # Trigger RETRY if job_id was present
        if job_id and selected_repo:
            try:
                from content_factory.models import ContentFactoryJob
                from integrations.services.article_generation import trigger_article_generation

                job = ContentFactoryJob.objects.get(job_id=job_id)
                if job.request_meta:
                    # Re-trigger the generation with original request
                    trigger_article_generation(slack_user_id, job.request_meta)
                    retried = True
                else:
                    logger.warning(f"Could not retry job {job_id}: No request_meta found")
            except Exception as e:
                logger.error(f"Failed to auto-retry job {job_id}: {e}")

    if flow is not None and is_org_oauth and chat_company is not None:
        import website_adapter
        if website_adapter.comes_here(config.website_connection, chat_user):
            from website_adapter.back_from_github import came_back
            try:
                if repos_data.get("total_count", len(repos)) != len(repos):
                    repos = github_callback_reasons.installation_inventory(access_token, installation_id)
                reason = came_back(config, chat_user, repos, installation_id)
            except Exception:
                logger.exception("website_not_connected organization=%s", org.pk)
                reason = github_callback_reasons.UNAVAILABLE
            return flow.redirect(reason)
    if flow and flow.inventory_only and is_org_oauth and chat_company is not None:
        if repos_data.get("total_count", len(repos)) != len(repos):
            # A second matching website may be on an unseen installation page.
            return flow.redirect(github_callback_reasons.MULTIPLE_REPOS)
        return flow.redirect(github_callback_reasons.bind_inventory_repository(
            config=config, user=chat_user, company=chat_company, repositories=repos,
            installation_id=installation_id, owner_click=flow.new_journey))
    if flow is not None and not flow.new_journey and is_org_oauth and chat_company is not None \
            and legacy_auto_bind_allowed:
        # A legacy Chat flow with no repository setup yet binds and starts
        # setup when exactly one repository is named like the domain;
        # otherwise (and for an organisation that already has a repository,
        # templates or components) the return below, as before.
        bound = github_callback_reasons.bind_legacy_domain_repository(
            config=config, user=chat_user, company=chat_company,
            repositories=repos, installation_id=installation_id)
        if bound:
            selected_repo = bound
    elif flow is not None and flow.new_journey:
        # New-journey Chat flows bind the domain's repository and start setup.
        reason = github_callback_reasons.NO_WEBSITE
        if is_org_oauth and chat_company is not None:
            reason = github_callback_reasons.bind_new_journey_repository(
                config=config, user=chat_user, company=chat_company,
                repositories=repos, installation_id=installation_id)
        return flow.redirect(reason)

    # Send the user back to the mlai.au page they started from. The origin URL
    # rides along in the signed `state` (GitHub returns it untouched) and is
    # re-validated against our trusted origins inside build_post_install_redirect_url;
    # when absent or untrusted we fall back to the configured app home. The
    # `github` status param lets the frontend surface the right toast/next step.
    if selected_repo:
        connection_status = "connected"
    elif len(repos) > 1:
        connection_status = "multiple_repos"
    else:
        connection_status = "no_repo"

    return oauth_return_redirect(
        build_post_install_redirect_url(
            oauth_state.return_url,
            github=connection_status,
            domain=normalized_domain,
            repo=selected_repo,
            retried="1" if retried else None,
        )
    )


def github_select_repo(request):
    """
    Handle repository selection from the list.
    """
    if request.method != 'POST':
        return HttpResponseBadRequest("Method not allowed")
        
    slack_user_id = request.POST.get('slack_user_id')
    github_repo = request.POST.get('github_repo')
    
    if not slack_user_id or not github_repo:
        return HttpResponseBadRequest("Missing slack_user_id or selection")

    try:
        integration = UserIntegration.objects.get(slack_user_id=slack_user_id)
        integration.github_repo = github_repo
        integration.save()
        
        # Trigger background scan
        from integrations.services.github import trigger_scan_async
        trigger_scan_async(slack_user_id)
        
        # Escape user-controlled repo name before reflecting it into HTML.
        # github_repo arrives from the POST body and is echoed straight back,
        # so an unescaped value is a reflected-XSS sink.
        safe_github_repo = escape(github_repo)
        return HttpResponse(f"""
        <html>
        <body style="font-family: sans-serif; text-align: center; padding-top: 50px;">
            <h1 style="color: green;">✅ Success!</h1>
            <p>Repository <strong>{safe_github_repo}</strong> has been linked.</p>
            <p>You can now close this window and return to Slack.</p>
        </body>
        </html>
        """)
    except UserIntegration.DoesNotExist:
        return HttpResponseBadRequest("Integration not found. Please try connecting again.")
