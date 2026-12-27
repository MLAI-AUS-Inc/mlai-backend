import logging
import uuid
from django.core.signing import TimestampSigner, BadSignature, SignatureExpired

logger = logging.getLogger(__name__)
signer = TimestampSigner()
MAGIC_LINK_KIND_USER = "user"


def _generate_magic_link_from_payload(data, base_url="https://www.med-hack.com"):
    token = signer.sign_object(data)
    return f"{base_url}/verify-email?token={token}"


def generate_magic_link(user, base_url="https://www.med-hack.com"):
    """
    Generates a signed magic link for an existing user.
    """
    return _generate_magic_link_from_payload(
        {
            'kind': MAGIC_LINK_KIND_USER,
            'user_id': user.pk,
            'auth_version': user.auth_version,
            'email': user.email,
        },
        base_url=base_url,
    )

def verify_magic_link(token, max_age=3600):
    """
    Verifies the magic link token and returns the payload if valid.
    """
    try:
        data = signer.unsign_object(token, max_age=max_age)
        email = data.get('email')
        logger.info("Magic link token verified successfully")
        return data
    except SignatureExpired:
        logger.warning("Magic link token has expired.")
        return None
    except BadSignature:
        logger.warning("Magic link token is invalid.")
        return None

APP_NAMES = {
    "hospital": "Med-Hack",
    "esafety": "the eSafety hackathon",
    "watt-the-hack": "Watt the Hack",
    "founder-tools": "MLAI Founder Tools",
    "content-factory": "Content Factory",
    "community-chat": "MLAI Chat",
    "admin": "MLAI operations",
    "kindness": "Hacks of Kindness",
}


def app_display_name(app_context):
    """Human name of the app a sign-in link opens, for the email copy."""
    return APP_NAMES.get(str(app_context or ""), "MLAI")


def _send_via_system_email(message_key, user, context, idempotency_key):
    """Send through our own Resend sender (system_email). Raises on failure."""
    from system_email import api as system_email

    if not system_email.routes_to_resend(message_key):
        raise RuntimeError(f"Resend route disabled for {message_key}")
    context = {"first_name": user.first_name or "", **context}
    return system_email.send(
        message_key,
        to=user.email,
        idempotency_key=idempotency_key,
        context=context,
        user_id=user.id,
    )


def send_magic_link_email(user, magic_link, *, app_context=None):
    """Send a one-use magic link for an existing user."""
    return _send_via_system_email(
        "magic_link",
        user,
        {"magic_link": magic_link, "app_name": app_display_name(app_context), "expires_minutes": 60},
        idempotency_key=f"magic/{uuid.uuid4()}",
    )


def send_password_reset_email(user, reset_link, delivery_id=None):
    """Send the one-use link without logging it. Outbox retries reuse the key."""
    from django.conf import settings

    ttl_minutes = max(1, int(getattr(settings, "PASSWORD_RESET_TTL_SECONDS", 3600)) // 60)
    return _send_via_system_email(
        "password_reset",
        user,
        {"reset_link": reset_link, "expires_minutes": ttl_minutes},
        idempotency_key=f"pwreset/{delivery_id}" if delivery_id else f"pwreset/{uuid.uuid4()}",
    )
