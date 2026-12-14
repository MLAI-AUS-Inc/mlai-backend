"""Serve the isolated, public verification UI on the allowlisted API origin."""

import re
import secrets
from urllib.parse import urlsplit

from django.conf import settings
from django.http import Http404
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.http import require_GET

from .turnstile import EMAIL_CODE_ACTION, is_configured


def _parent_origins():
    # Only actual Chat webviews and web frontends. Other callback schemes in
    # COMMUNITY_CHAT_ALLOWED_ORIGINS are not valid message destinations.
    for origin in settings.COMMUNITY_CHAT_ALLOWED_ORIGINS:
        if origin in ("tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"):
            yield origin
        elif re.fullmatch(r"https://[a-zA-Z0-9.-]+(:[0-9]+)?", origin):
            yield origin
        elif settings.DEBUG and re.fullmatch(r"http://(localhost|127\.0\.0\.1)(:[0-9]+)?", origin):
            yield origin


@require_GET
@never_cache
@xframe_options_exempt
def email_code_widget(request):
    """Allow embedding only from Chat. The frame never receives the user's email."""
    if not (settings.COMMUNITY_CHAT_EMAIL_CODE_AUTH_ENABLED
            and settings.COMMUNITY_CHAT_TURNSTILE_ENABLED
            and is_configured()
            and urlsplit("//" + request.get_host()).hostname in settings.TURNSTILE_HOSTNAMES):
        raise Http404
    nonce = secrets.token_urlsafe(24)
    parents = list(_parent_origins())
    ancestors = " ".join(parents) or "'none'"
    response = render(request, "community_chat/email_code_widget.html", {
        "nonce": nonce,
        "parents": parents,
        "site_key": settings.TURNSTILE_SITE_KEY,
        "action": EMAIL_CODE_ACTION,
    })
    response["Content-Security-Policy"] = (
        "default-src 'none'; base-uri 'none'; form-action 'none'; "
        f"frame-ancestors {ancestors}; "
        f"script-src 'nonce-{nonce}' https://challenges.cloudflare.com; "
        "frame-src https://challenges.cloudflare.com; connect-src https://challenges.cloudflare.com; "
        "style-src 'unsafe-inline'; img-src data: https://challenges.cloudflare.com"
    )
    response["Referrer-Policy"] = "strict-origin"
    response["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response
