"""Single-use company-bound browser handoff into existing provider OAuth."""
import hashlib
import re
import secrets
from urllib.parse import urlencode
from uuid import UUID
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.http import HttpResponseBadRequest, QueryDict
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from community_chat.account_sessions import _valid_session
from community_chat.models import CommunityChatAccountSession
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from founder_tools.membership import companies_for_user
from founder_tools.models import VibeRaisingCompany
from integrations.api_views_connectors import HumanitixConnectView, LumaConnectView
from integrations.models import ExternalServiceConnection, GoogleConnection
from integrations.services.external_connectors import disconnect_external_connection
from integrations.services.github_callback_reasons import NO_WEBSITE, NO_WEBSITE_DETAIL, log_return
from integrations.views import connector_connect
from startup_updates.data_deletion import disconnect_gmail_for_user
from .lifecycle import HIDDEN_PULSE_PROVIDERS, OAUTH_PROVIDERS, UPDATE_PROVIDERS
from .source_preferences import set_source_preference
from .views import ChatStartupAccess, enabled

SALT = "chat-startup-source-v1"
PROVIDERS = OAUTH_PROVIDERS | {"google", "google_search_console", "github"}
PROVIDER_ALIASES = {"google-drive": "google_drive", "google-analytics": "google_analytics",
    "google-search-console": "google_search_console", "bank-feed": "bank_feed"}
_UPDATE_ID = re.compile(r"[1-9][0-9]{0,17}")


def pulse_return_context(data):
    """The Pulse draft to return to after a connect: from=updates and the update id.

    Only these two routing values are kept; anything else is discarded.
    """
    data = data if isinstance(data, dict) or hasattr(data, "get") else {}
    if data.get("from") != "updates":
        return {}
    context = {"from": "updates"}
    update_id = data.get("updateId", data.get("update_id"))
    if isinstance(update_id, bool):
        update_id = None
    if isinstance(update_id, int):
        update_id = str(update_id)
    if isinstance(update_id, str) and _UPDATE_ID.fullmatch(update_id):
        context["update_id"] = update_id
    return context


def chat_connection_return_url(company_id, provider, *, return_to=None, context=None, error=None):
    """Where Chat shows the result of a connect.

    Web: ``/my-startup/connections?company_id=…&connected=<provider>`` plus the
    Pulse context (``from=updates``, ``update_id``) and, on failure,
    ``error=<reason>``. Native: the fixed ``mlaichat://connections`` link,
    which already names the provider and accepts no other parameters.
    """
    if return_to in {"mobile", "desktop-dev"}:
        scheme = "mlaichat-dev" if return_to == "desktop-dev" else "mlaichat"
        return f"{scheme}://connections?" + urlencode({"company_id": str(company_id), "provider": provider})
    params = {"company_id": str(company_id), "connected": provider, **pulse_return_context(context or {})}
    if error:
        params["error"] = error
    return settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/") + "/my-startup/connections?" + urlencode(params)


def _bad_ticket_redirect(ticket, reason):
    """Return a signed but unusable non-GitHub ticket to Chat with a reason.

    The signature proves the routing data is ours; its age is not checked and
    nothing else in it is used. Chat checks ownership of the company itself.
    """
    from integrations.services.chat_oauth_return import oauth_return_redirect
    try:
        payload = signing.loads(ticket, salt=SALT)
    except (signing.BadSignature, ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get("provider") not in PROVIDERS - {"github"}:
        return None
    try:
        company_id = str(UUID(str(payload.get("company"))))
    except (ValueError, TypeError):
        return None
    return oauth_return_redirect(chat_connection_return_url(company_id, payload["provider"],
        return_to=payload.get("return_to"), context=payload.get("return_context"), error=reason))


def consume_ticket(ticket):
    """Consume once before entering provider OAuth; reject tampering and replay.

    The ticket is minted when the founder presses Connect and is spent at once
    by the browser hop, so five minutes is plenty; the GitHub state it leads
    to is what has to outlive the founder's time on GitHub.
    """
    payload = signing.loads(ticket, salt=SALT, max_age=300)
    key = "startup-connect-used:" + hashlib.sha256(ticket.encode()).hexdigest()
    if not cache.add(key, True, timeout=301):
        raise signing.BadSignature("Connection link already used.")
    return payload


def _has_website(company):
    """A startup needs an established organisation and public address before travel."""
    from content_factory.founder_journey_cohort import organization_has_website
    return bool(company.organization_id and organization_has_website(company.organization))


def _peek_github_ticket(ticket):
    """A valid, unexpired GitHub ticket's owned company, read without consuming it."""
    try:
        payload = signing.loads(ticket, salt=SALT, max_age=300)
        if payload.get("provider") != "github":
            return None, None
        session = CommunityChatAccountSession.objects.filter(pk=payload["session"], user_id=payload["uid"]).first()
        if not _valid_session(session, timezone.now()):
            return None, None
        company = companies_for_user(session.user).get(pk=payload["company"])
    except (signing.BadSignature, KeyError, ValueError, TypeError, AttributeError, VibeRaisingCompany.DoesNotExist):
        return None, None
    return payload, company


def _bad_ticket_is_signed(ticket):
    """Whether a bad GitHub ticket is one we signed (expired, replayed or for an ended session).

    Such a ticket goes to the fixed route, so Chat can restart the connection
    in one click. A tampered ticket keeps today's 400. Nothing in it is used.
    """
    try:
        payload = signing.loads(ticket, salt=SALT)
    except (signing.BadSignature, ValueError, TypeError):
        return False
    return isinstance(payload, dict) and payload.get("provider") == "github"


def _github_return(payload, company):
    """Where a founder comes back to from GitHub: the website page, or the app they started in."""
    from integrations.services.github_callback_reasons import chat_return_url
    return chat_return_url(company_id=company.pk, return_to=payload.get("return_to"))


def _back_without_github(reason, payload, company):
    from integrations.services.github_callback_reasons import redirect_with_reason
    from website_adapter import trips
    if payload.get("attempt_id") and company.organization_id:
        trips.ended(company.organization, reason, user=get_user_model().objects.get(pk=payload["uid"]),
                    company_id=company.pk, attempt_id=payload["attempt_id"], launch_id=payload.get("launch_id"))
    return redirect_with_reason(reason, organization=company.organization, company_id=company.pk,
                                return_url=_github_return(payload, company))


class ConnectView(ChatStartupAccess, APIView):
    def post(self, request, provider):
        provider = PROVIDER_ALIASES.get(provider, provider)
        if provider in {"luma", "humanitix"}:
            response = (LumaConnectView if provider == "luma" else HumanitixConnectView)().post(request)
            if response.status_code == 200 and isinstance(response.data, dict):
                response.data["connected"] = any(
                    (row.get("provider") or row.get("key")) == provider and row.get("status") == "connected"
                    for row in response.data.get("sources", []) if isinstance(row, dict))
            return response
        if provider not in PROVIDERS:
            raise ValidationError("This source does not support browser connection.")
        if provider in HIDDEN_PULSE_PROVIDERS:
            raise ValidationError({"detail": "Pulse does not read this tool yet."})
        if provider == "github" and not _has_website(self.company):
            log_return(self.company.organization, NO_WEBSITE)
            return Response({"detail": NO_WEBSITE_DETAIL, "reason": NO_WEBSITE}, status=409)
        attempt = {}
        data = getattr(request, "data", {})
        return_to = data.get("returnTo")
        if provider == "github":
            from website_adapter import authority, trips
            from website_adapter.connecting import CantConnect
            if return_to not in (None, "mobile", "desktop-dev"):
                raise ValidationError({"detail": "Choose a supported app to return to."})
            if any(key in data for key in ("requestId", "expectedTargetRevision", "returnIntent", "version")) and not authority.enabled():
                return Response({"detail": "Refresh your website and try again."}, status=409)
            try:
                attempt = trips.start(self.company.organization, request.user, self.company.pk, request.auth.pk, data,
                                      deliberate=getattr(self, "website_setup", False))
            except CantConnect as why:
                return Response({"detail": why.words}, status=why.status)
        ticket = signing.dumps({"uid": request.user.pk, "company": str(self.company.pk), **attempt,
            "session": str(request.auth.pk), "provider": provider,
            "return_to": return_to if return_to in ("mobile", "desktop-dev") else None,
            **({"existing_installation": True} if provider == "github"
               and getattr(request, "data", {}).get("existing_installation") is True else {}),
            "return_context": None if provider == "github" else pulse_return_context(data) or None,
            "nonce": secrets.token_urlsafe(24)}, salt=SALT)
        url = request.build_absolute_uri(reverse("chat_startups_connect_browser"))
        result = {"authorizationUrl": f"{url}?{urlencode({'ticket': ticket})}"}
        if attempt and data.get("requestId"):
            result["attemptId"] = attempt["attempt_id"]
        return Response(result, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


class DisconnectView(ChatStartupAccess, APIView):
    """Manage defaults and disconnect only the chosen startup's own credentials."""
    def post(self, request, provider):
        provider = PROVIDER_ALIASES.get(provider, provider)
        if "crmEnabled" in request.data:
            from crm.access import crm_access
            from crm.source_accounts import select_crm_source
            from rest_framework.exceptions import PermissionDenied
            if not crm_access(request)["can_view"]:
                raise PermissionDenied("Only an MLAI admin can select community CRM sources.")
            try:
                row = select_crm_source(user=request.user, organization=self.company.organization,
                    provider=provider, connection_id=request.data.get("connectionId"), enabled=request.data["crmEnabled"])
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
            return Response({"connectionId": row.pk, "crmEnabled": request.data["crmEnabled"]})
        if "reportAccountId" in request.data:
            if provider not in UPDATE_PROVIDERS:
                raise ValidationError("Choose a supported connection.")
            from integrations.services.source_accounts import select_report_account
            try:
                connection = select_report_account(request.user, self.company.organization, provider, request.data["reportAccountId"])
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
            return Response({"reportAccountId": connection.pk})
        return Response(set_source_preference(self.company, provider, request.data.get("enabled")))

    def delete(self, request, provider):
        provider = PROVIDER_ALIASES.get(provider, provider)
        if provider not in UPDATE_PROVIDERS:
            raise ValidationError("Choose a supported connection.")
        if self.company.organization is None:
            return Response({"status": "not_connected"})
        if provider == "gmail":
            queryset = GoogleConnection.objects.filter(user=request.user, organization=self.company.organization)
        else:
            queryset = ExternalServiceConnection.objects.filter(user=request.user,
                organization=self.company.organization, provider=provider).exclude(status="disconnected")
        connection_id = request.data.get("connectionId")
        if connection_id is None:
            ids = list(queryset.values_list("pk", flat=True)[:2])
            if len(ids) > 1:
                raise ValidationError("Choose the account to disconnect.")
            if not ids:
                return Response({"status": "not_connected"})
            connection_id = ids[0]
        if isinstance(connection_id, bool) or not isinstance(connection_id, int) or not queryset.filter(pk=connection_id).exists():
            raise ValidationError("That account is not connected to this startup.")
        if provider == "gmail":
            return Response(disconnect_gmail_for_user(request.user, organization=self.company.organization,
                connection_id=connection_id, delete_derived_data=False))
        disconnect_external_connection(request.user, connection_id)
        return Response({"status": "disconnected", "connectionId": connection_id})


def connect_browser(request):
    """Only signed server-selected company/provider data reaches the OAuth view."""
    from integrations.services import github_callback_reasons as reasons
    if not enabled():
        peeked, peeked_company = _peek_github_ticket(request.GET.get("ticket", ""))
        if peeked_company is not None:
            return _back_without_github(reasons.UNAVAILABLE, peeked, peeked_company)
        from integrations.services.connector_returns import UNAVAILABLE
        returned = _bad_ticket_redirect(request.GET.get("ticket", ""), UNAVAILABLE)
        if returned is not None:
            return returned
        return HttpResponseBadRequest("Startup connections are unavailable.")
    try:
        payload = consume_ticket(request.GET.get("ticket", ""))
        session = CommunityChatAccountSession.objects.select_related("user").filter(
            pk=payload["session"], user_id=payload["uid"],
        ).first()
        if not _valid_session(session, timezone.now()):
            raise ValueError("Chat session is no longer valid")
        user = session.user
        company = companies_for_user(user).get(pk=payload["company"])
        provider = payload["provider"]
        if provider not in PROVIDERS:
            raise ValueError("Unknown provider")
    except (signing.BadSignature, KeyError, ValueError, get_user_model().DoesNotExist, VibeRaisingCompany.DoesNotExist):
        bad_ticket = request.GET.get("ticket", "")
        if _bad_ticket_is_signed(bad_ticket):
            # Nothing in a bad ticket is used: the fixed route only.
            fixed = reasons.state_expired_redirect()
            if fixed is not None:
                return fixed
        from integrations.services.connector_returns import EXPIRED
        returned = _bad_ticket_redirect(bad_ticket, EXPIRED)
        if returned is not None:
            return returned
        return HttpResponseBadRequest("This connection link expired or was already used. Start again in MLAI Chat.")
    request.user = user
    request.chat_oauth_context = {"chat_session_id": str(session.pk), "chat_company_id": str(company.pk), "user_id": user.pk}
    if getattr(company, "organization_id", None) is not None:
        request.chat_oauth_context["organization_id"] = company.organization_id
    if provider == "github":
        response = _to_github(request, payload, company)
    else:
        query = QueryDict(mutable=True)
        query.update({"company_id": str(company.pk), "next": chat_connection_return_url(
            company.pk, provider, return_to=payload.get("return_to"), context=payload.get("return_context"))})
        if provider == "gmail":
            query["scope"] = "gmail"
        elif provider in {"google", "google_search_console"}:
            query["scope"] = "website_baseline"
        request.GET = query
        response = connector_connect(request, "google" if provider == "google_search_console" else provider)
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _to_github(request, payload, company):
    from content_factory.founder_journey_cohort import organization_has_website
    from founder_tools.services import founder_actor_id_for_user
    from website_adapter import trips
    from website_adapter.connecting import CantConnect
    from integrations.services import github_callback_reasons as reasons
    from integrations.services.github_connections import (
        build_github_installation_url, build_github_oauth_state, existing_installation_authorization_url,
    )
    organization = company.organization
    if not organization or not organization_has_website(organization):
        return _back_without_github(reasons.NO_WEBSITE, payload, company)
    try:
        trips.advance(organization, request.user, company.pk, payload["session"], payload)
    except CantConnect:
        return reasons.state_expired_redirect() or HttpResponseBadRequest("Start again in MLAI Chat.")
    if not (getattr(settings, "GITHUB_OAUTH_CLIENT_ID", "") and getattr(settings, "GITHUB_OAUTH_CLIENT_SECRET", "")):
        return _back_without_github(reasons.UNAVAILABLE, payload, company)
    existing_installation = payload.get("existing_installation") is True
    state = build_github_oauth_state(domain=organization.domain,
        slack_user_id=founder_actor_id_for_user(request.user), return_url=_github_return(payload, company),
        chat_context={**request.chat_oauth_context, "organization_id": organization.pk,
            "attempt_id": payload["attempt_id"], "launch_id": payload["launch_id"],
            **({"existing_installation": True} if existing_installation else {})})
    # Who only signs in again comes back without installation_id: GitHub is asked for theirs then.
    return redirect(existing_installation_authorization_url(state.raw) if existing_installation
                    else build_github_installation_url(state.raw))
