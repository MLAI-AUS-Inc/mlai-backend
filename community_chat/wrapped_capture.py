"""Purpose-specific Wrapped grant. The capture page never receives account credentials."""

import hashlib
import json
import os
import re
import secrets
import subprocess
import time
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET, require_POST

from . import account_sessions, media_intel_shows, wrapped, wrapped_attendance
from .models import CommunityChatAccountSession
from .onboarding import has_community_access

LIFETIME = 300
MAX_BODY = 950_000
VERIFIER = "/opt/wrapped/bin/python"
INVALID = "This camera check has ended. Start a new one from your MLAI Chat profile."
UNAVAILABLE = "Wrapped is temporarily unavailable. Please try again later."


def enabled():
    return (settings.COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED and wrapped.enabled()
            and wrapped.maker.enabled() and media_intel_shows.approved_matcher()
            and os.access(VERIFIER, os.X_OK))


def _has_check_in(user):
    return bool(wrapped_attendance.attendance(user, wrapped.year()))


def eligible(user):
    return enabled() and _has_check_in(user)


def _key(ticket):
    return "wrapped:capture:" + hashlib.sha256(ticket.encode()).hexdigest()


def _active(user_id):
    return f"wrapped:active:{user_id}"


def _version(row):
    return [str(row.pk), row.state, row.attempts, row.failure_code, str(row.show_id),
            row.consent_version] if row else None


def revoke(user_id):
    cache.delete(_active(user_id))


@sensitive_variables()
def issue(user, session, body):
    """Issue a camera link. Opening it grants no permission to use a face."""
    row = wrapped.current(user)
    if not wrapped.available(user, row):
        raise wrapped._unavailable()
    if not enabled():
        raise wrapped.WrappedError("capture_unavailable", UNAVAILABLE, 503)
    if not _has_check_in(user):
        raise wrapped.WrappedError(
            "capture_unavailable", f"We couldn’t find an MLAI event check-in for you in {wrapped.year()}.", 409,
        )
    wrapped._check_startable(row)
    if row and row.state != wrapped.State.WITHDRAWN and (
            row.consent_version not in wrapped.AUTOMATIC_VERSIONS or row.maker != wrapped.MEDIA_INTEL
            or row.selfie or wrapped.maker._withdrawing(row)):
        raise wrapped.WrappedError("restart_required", "Delete your earlier request or wait for cleanup.", 409)
    if not session or session.user_id != user.pk or set(body) != {"consent_version"}:
        raise wrapped._invalid()
    if body["consent_version"] != wrapped.CONSENT_VERSION:
        raise wrapped.WrappedError("consent_version_changed", "Please read the updated camera notice.", 409)
    now = timezone.now()
    ticket = secrets.token_urlsafe(32)
    key = _key(ticket)
    grant = {
        "uid": str(user.pk), "session": str(session.pk), "version": wrapped.CONSENT_VERSION,
        "year": wrapped.year(), "previous": _version(row),
        "target": secrets.choice(("left", "right")), "blinks": secrets.choice((1, 2)),
        "proof": secrets.token_urlsafe(32), "expires": now.timestamp() + LIFETIME,
    }
    cache.set(key, grant, LIFETIME)
    cache.set(_active(user.pk), key, LIFETIME)
    url = settings.DEFAULT_BACKEND_URL.rstrip("/") + reverse("wrapped_camera")
    return {"url": f"{url}#{ticket}", "expires_at": now + timedelta(seconds=LIFETIME)}


@never_cache
@require_GET
def camera(request):
    """Separate camera permission from the Chat shell and public share pages."""
    if not enabled():
        raise Http404
    response = render(request, "community_chat/wrapped_camera.html")
    response["Content-Security-Policy"] = (
        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; "
        "script-src 'self' 'wasm-unsafe-eval'; style-src 'self'; img-src 'self' blob:; "
        "connect-src 'self'; media-src 'self' blob:; worker-src 'self' blob:"
    )
    response["Referrer-Policy"] = "no-referrer"
    response["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=()"
    response["Cross-Origin-Opener-Policy"] = "same-origin"
    return response


def _invalid():
    return JsonResponse({"error": "invalid_or_expired_check", "detail": INVALID}, status=400)


def _check_unavailable():
    return JsonResponse({"error": "check_unavailable", "detail": UNAVAILABLE}, status=503)


def _session(grant, key):
    if (not grant or grant["year"] != wrapped.year() or grant["version"] != wrapped.CONSENT_VERSION
            or grant["expires"] <= time.time() or cache.get(_active(grant["uid"])) != key):
        return None
    session = CommunityChatAccountSession.objects.select_related("user").filter(
        pk=grant["session"], user_id=grant["uid"],
    ).first()
    if not account_sessions._valid_session(session, timezone.now()) or not has_community_access(session.user):
        return None
    try:
        account_sessions._validate_device_owner(session)
    except account_sessions.InvalidAccountSession:
        return None
    row = wrapped.current(session.user)
    if _version(row) != grant["previous"] or not wrapped.available(session.user, row):
        return None
    return session


@sensitive_variables()
def _verify(grant, frames):
    """Only a verifier-selected image can cross the boundary into the matching service."""
    if (not isinstance(frames, list) or len(frames) != 3 + 2 * grant["blinks"]
            or any(not isinstance(f, str) or not 0 < len(f) <= 131_072 for f in frames)):
        return None
    payload = {"frames": frames, "blinks": grant["blinks"], "target": grant["target"]}
    result = subprocess.run(
        [VERIFIER, "-I", str(Path(__file__).with_name("wrapped_vision.py"))],
        input=json.dumps(payload).encode(), capture_output=True, timeout=18,
        env={"MPLCONFIGDIR": "/opt/wrapped/mpl", "MPLBACKEND": "Agg", "OPENBLAS_NUM_THREADS": "1",
             "OMP_NUM_THREADS": "1", "HOME": "/nonexistent"},
    )
    if result.returncode == 2:
        return None
    if result.returncode or not result.stdout.startswith(b"\xff\xd8\xff"):
        raise OSError("Camera verifier unavailable")
    return SimpleUploadedFile("wrapped.jpg", result.stdout, "image/jpeg")


@never_cache
@require_POST
@csrf_exempt  # Single-use fragment capability, no ambient credentials.
@sensitive_variables()
def step(request):
    if (request.content_type != "application/json"
            or request.headers.get("Origin") != settings.DEFAULT_BACKEND_URL.rstrip("/")
            or request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
        return _invalid()
    if not enabled():
        return _check_unavailable()
    try:
        if not 0 < int(request.META.get("CONTENT_LENGTH") or 0) <= MAX_BODY:
            return _invalid()
        data = json.loads(request.read(MAX_BODY + 1))
        ticket = data.get("ticket") if isinstance(data, dict) else None
        if not isinstance(ticket, str) or not re.fullmatch("[a-zA-Z0-9_-]{43}", ticket):
            return _invalid()
    except (ValueError, RecursionError):
        return _invalid()
    key = _key(ticket)
    grant = cache.get(key)
    session = _session(grant, key)
    if not session:
        return _invalid()
    if set(data) == {"ticket"}:
        cache.add(key + ":prompt", time.time(), LIFETIME)
        return JsonResponse({
            "consent_version": grant["version"],
            "target": grant["target"], "blinks": grant["blinks"], "proof": grant["proof"],
            "seconds_left": max(0, int(grant["expires"] - time.time())),
            "year": grant["year"], "member": wrapped.display_name(session.user),
        })
    prompted = cache.get(key + ":prompt")
    if (set(data) != {"ticket", "proof", "frames", "consent"} or data["consent"] is not True
            or not isinstance(data["proof"], str) or not data["proof"].isascii()
            or not secrets.compare_digest(grant["proof"], data["proof"])
            or not prompted or time.time() - prompted < 1.0
            or not cache.delete(key)):  # Redis DEL has exactly one winner. Eviction fails closed.
        return _invalid()
    try:
        photo = _verify(grant, data.pop("frames"))
        if not photo:
            return JsonResponse({"error": "check_failed", "detail": "We couldn’t verify this capture. "
                                 "Start a fresh camera check in MLAI Chat."}, status=400)
        with photo:
            session = _session(grant, key)
            if not session or not eligible(session.user):
                return _invalid()
            wrapped.start(
                session.user, photo=photo, consent_version=grant["version"], photo_match=data["consent"],
                client_id=session.client_id, platform=session.platform,
                capture=(grant, key),
            )
    except wrapped.WrappedError as error:
        return JsonResponse({"error": error.code, "detail": error.detail}, status=error.status)
    except (OSError, subprocess.SubprocessError):
        return _check_unavailable()
    # Web Chat opens a disposable camera tab. Native clients use a separate browser.
    return JsonResponse({"complete": True, "close_tab": session.platform == "web"})


def authorise_commit(user, row, capture):
    """Check again under the member lock in case of withdrawal, retry or logout."""
    grant, key = capture
    session = _session(grant, key)
    if (not session or session.user_id != user.pk or grant["previous"] != _version(row)
            or not eligible(user)):
        raise wrapped.WrappedError("invalid_or_expired_check", INVALID, 409)
