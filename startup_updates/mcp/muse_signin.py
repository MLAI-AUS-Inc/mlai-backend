"""Same-origin test login and consent, available only inside a pending Muse OAuth request."""
from django.core.cache import cache
from django.http import HttpResponse, HttpResponseRedirect
from django.middleware.csrf import get_token
from django.template.loader import render_to_string
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST
from rest_framework.exceptions import Throttled

from core.auth_throttles import RateLimit, client_ip, enforce_rate_limits

from . import muse_review, oauth, private_drafts
from .config import SOCIALS_SCOPE, public_base


def _secure(request):
    return request.is_secure() and "https://" + request.get_host() == public_base()


def _protect(response):
    response["Cache-Control"] = "no-store"
    # Preserve Origin for the same-site form POST. Send nothing to the callback.
    response["Referrer-Policy"] = "no-referrer" if response.has_header("Location") else "same-origin"
    response["X-Content-Type-Options"] = "nosniff"
    # Browsers may enforce form-action through the final redirect. The form
    # itself posts locally and a 303 takes only the OAuth result to the portal.
    response["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'self' " + muse_review.CALLBACK)
    return response


def _expired():
    return _protect(HttpResponse("Start a new credential test from the Muse portal.", status=400))


def consent_page(request, intent, error="", status=200):
    if not _secure(request):
        return _expired()
    options = [(scope, title) for _, title, _, scope in private_drafts.CAPABILITIES if scope in intent["scopes"]]
    if SOCIALS_SCOPE in intent["scopes"]:
        options.append((SOCIALS_SCOPE, "Read the fictional calendar and simulate text posts to the test Page"))
    # No RequestContext or Chat session. Never echo login data on a failed attempt.
    html = render_to_string("startup_updates/muse_review.html", {
        "csrf_token": get_token(request), "options": options, "request_id": intent["requestId"], "error": error})
    return _protect(HttpResponse(html, status=status))


@require_POST
@sensitive_post_parameters()
@csrf_protect
@sensitive_variables()
def submit(request):
    if (not _secure(request) or request.headers.get("Origin") != public_base()
            or request.content_type != "application/x-www-form-urlencoded" or request.GET):
        return _expired()
    form = request.POST
    if (set(form) - {"csrfmiddlewaretoken", "request_id", "username", "password", "scope", "action"}
            or any(len(form.getlist(field)) != 1 for field in form if field != "scope")
            or form.get("action") not in ("approve", "deny")):
        return _expired()
    request_id = form.get("request_id", "")
    try:
        with oauth.lock("intent", request_id):
            intent = muse_review.intent_for(request_id)
            if form["action"] == "deny":
                cache.delete(oauth.key("muse-intent", request_id))
                return _protect(HttpResponseRedirect(oauth.callback_url(intent, error="access_denied"), status=303))
            scopes = form.getlist("scope")
            if (not set(scopes) <= set(intent["scopes"])
                    or not private_drafts.valid_selection(scopes, directory_socials=True)):
                return consent_page(request, intent, "Choose at least one permission. To edit drafts, also allow reading them.", 400)
            username = form.get("username", "").strip().lower()
            enforce_rate_limits([
                RateLimit("muse-test-login", "ip", client_ip(request), 20, 600),
                RateLimit("muse-test-login", "account", username, 10, 600),
                RateLimit("muse-test-login", "request", request_id, 5, 600),
            ])
            slot = muse_review.login_slot(username, form.get("password", ""))
            if slot is None:
                return consent_page(request, intent, "Check the supplied test email and password.", 401)
            target = muse_review.complete(intent, slot, scopes)
            return _protect(HttpResponseRedirect(target, status=303))
    except Throttled as exc:
        response = _protect(HttpResponse("Too many attempts. Try again later.", status=429))
        response["Retry-After"] = str(exc.wait)
        return response
    except oauth.OAuthError:
        return _expired()
