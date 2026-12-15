"""Short-lived, email-bound motion prompts for first-time Chat signups."""

import hashlib
import json
import math
import secrets
import time
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db.models import F
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET, require_POST

from system_email import api as system_email

from .email_codes import code_digest, pending_face_digest
from .models import CommunityChatEmailCodeChallenge

LINK_SALT = "community_chat.signup_link.v1"
PROMPT_SALT = "community_chat.signup_prompt.v1"


@sensitive_variables()
def send_signup_link(email, challenge, token, delivery_id):
    """Send a stable fragment link on retries. There is no usable OTP yet."""
    if not system_email.routes_to_resend("chat_sign_in_code"):
        raise RuntimeError("signup_face_email_unconfigured")
    ticket = signing.Signer(salt=LINK_SALT).sign_object([challenge.pk.hex, token])
    url = settings.DEFAULT_BACKEND_URL.rstrip("/") + reverse("chat_face_page")
    result = system_email.send(
        "chat_signup_face", to=email, idempotency_key=f"chat-code/{delivery_id}",
        context={
            "check_url": f"{url}#{ticket}",
            "expires_minutes": max(1, math.ceil(settings.COMMUNITY_CHAT_EMAIL_CODE_TTL_SECONDS / 60)),
        },
    )
    return {"id": result.provider_message_id}


def _available():
    # Switching off issuance must still let already-sent links finish.
    return settings.COMMUNITY_CHAT_EMAIL_CODE_AUTH_ENABLED and settings.COMMUNITY_CHAT_SIGNUP_ENABLED


@require_GET
@never_cache
def face_page(request):
    """Loading the email link (including by a scanner) never opens a camera or consumes a proof."""
    if not _available():
        raise Http404
    response = render(request, "community_chat/face_check.html")
    response["Content-Security-Policy"] = (
        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; "
        "script-src 'self' 'wasm-unsafe-eval'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; media-src 'self' blob:; worker-src 'self' blob:"
    )
    response["Referrer-Policy"] = "no-referrer"
    response["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=()"
    response["Cross-Origin-Opener-Policy"] = "same-origin"
    return response


def _invalid():
    return JsonResponse({"error": "invalid_or_expired_check"}, status=400)


def _prompt(binding, phase, target, now):
    proof = signing.Signer(salt=PROMPT_SALT).sign_object(
        [binding, phase, target, now, secrets.token_urlsafe(12)]
    )
    return JsonResponse({"phase": phase, "target": target, "proof": proof})


def _matches(events, expected, minimums, elapsed):
    """Only discrete gesture transitions and relative times can enter a proof."""
    if not isinstance(events, list) or len(events) != len(expected):
        return False
    previous = 0
    for event, gesture, minimum in zip(events, expected, minimums):
        if not isinstance(event, list) or len(event) != 2 or event[0] != gesture:
            return False
        current = event[1]
        if type(current) is not int or current - previous < minimum or current > elapsed + 100:
            return False
        if gesture == "open" and current - previous > 1000:
            return False
        previous = current
    return True


@never_cache
@require_POST
@csrf_exempt  # No ambient credentials. The signed email token is required on every request.
@sensitive_variables()
def face_step(request):
    """Validate timed prompts, then atomically replace one pending proof with an ordinary OTP."""
    if not _available():
        raise Http404
    if (request.content_type != "application/json" or request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
            or request.headers.get("Origin", settings.DEFAULT_BACKEND_URL.rstrip("/")) != settings.DEFAULT_BACKEND_URL.rstrip("/")):
        return _invalid()
    try:
        if int(request.META.get("CONTENT_LENGTH") or 0) > 4096:
            return _invalid()
        data = json.loads(request.read(4097))
        if not isinstance(data, dict) or set(data) not in ({"ticket"}, {"ticket", "proof", "events"}):
            return _invalid()
        ticket = data["ticket"]
        if not isinstance(ticket, str) or len(ticket) > 512:
            return _invalid()
        pk, token = signing.Signer(salt=LINK_SALT).unsign_object(ticket)
        challenge_id = UUID(hex=pk)
        binding = hashlib.sha256(ticket.encode()).hexdigest()
        if "proof" in data:
            if not isinstance(data["proof"], str):
                return _invalid()
            bound, phase, target, issued, _ = signing.Signer(salt=PROMPT_SALT).unsign_object(data["proof"])
            if not secrets.compare_digest(bound, binding):
                return _invalid()
    except (ValueError, TypeError, signing.BadSignature, RecursionError):
        return _invalid()

    # Only a valid signed ticket can allocate a rate-limit key or reach the DB.
    key = f"chat:signup-face:{binding}"
    try:
        limited = not cache.add(key, 1, timeout=60) and cache.incr(key) > 36
    except ValueError:  # The window expired between ADD and INCR.
        limited = False
    if limited:
        return JsonResponse({"error": "try_later"}, status=429)
    pending = CommunityChatEmailCodeChallenge.objects.filter(
        pk=challenge_id, user_id__isnull=True, onboarding_version=1,
        code_digest=pending_face_digest(challenge_id, token),
        consumed_at__isnull=True, invalidated_at__isnull=True, expires_at__gt=timezone.now(),
        attempt_count__lt=F("max_attempts"),
    ).exclude(encrypted_signup_email="")
    now = time.time_ns() // 1_000_000
    if "proof" not in data:
        if not pending.exists():
            return _invalid()
        return _prompt(binding, "turn", secrets.choice(("left", "right")), now)

    elapsed = now - issued
    if not 0 <= elapsed <= 65000:
        return _invalid()
    if phase == "turn":
        if (elapsed < 1000 or not _matches(data["events"], ["centre", target, "centre"],
                                           [500, 240, 250], elapsed) or not pending.exists()):
            return _invalid()
        return _prompt(binding, "blink", secrets.choice((1, 2)), now)
    if phase != "blink" or elapsed < 100 * target or not _matches(
        data["events"], ["closed", "open"] * target, [10, 10] * target, elapsed,
    ):
        return _invalid()

    # Compare and swap. A resend, simultaneous completion, expiry or deletion
    # fences this link. Normal OTP consumption still owns all account creation.
    code = f"{secrets.randbelow(1_000_000):06d}"
    if pending.update(code_digest=code_digest(challenge_id, code)) != 1:
        return _invalid()
    return JsonResponse({"code": code})
