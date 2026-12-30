"""Text-only, owner-scoped DM transport for an explicitly provisioned Grok routine."""

from datetime import timedelta
import hashlib
import json
import secrets

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied

from . import dot_timeline, grok_routine_link, webhook_transport
from .private_dm_timeline import TURN_ID, PrivateTimeline, check_text

SOURCE = "grok-private-dm"
TURN_TTL = timedelta(minutes=30)
CURSOR_SALT = "agent_runtime.grok_routine.before.v1"


class RoutineUnavailable(APIException):
    status_code = 503
    default_detail = "Grok routine delivery could not be confirmed. Check this DM before sending again."


def _timeline(binding):
    # Keep the original source, key namespace, resource, IDs and salt for existing DMs.
    resource = f"grok-private:{binding.installation.pk}:{binding.revision}"
    return PrivateTimeline(SOURCE, resource, "mlai.grok-routine.", "$grok-", CURSOR_SALT, RoutineUnavailable)


def send_text(binding, text, transaction_id, owner_request=None):
    timeline = _timeline(binding)
    source_id = timeline.transaction_key(text, transaction_id)
    request_id = secrets.token_urlsafe(32)
    # Commit the correlation before HTTPS. A fast bot can reply during the POST.
    with transaction.atomic():
        grok_routine_link.require_current(binding)
        event, created = timeline.store_request(source_id, text, request_id, "submitting", owner_request)
    if not created:
        if event.payload["state"] in {"accepted", "replied"}:
            return timeline.receipt(event)
        # Never replay an ambiguous trigger. Grok does not document an idempotency key.
        raise RoutineUnavailable()

    trigger = {"request_id": request_id, "message": text}
    if owner_request:
        trigger["owner_request"] = owner_request
    body = json.dumps(trigger, ensure_ascii=False).encode()
    try:
        response = webhook_transport.post_webhook(binding.webhook_url, body,
            {"Authorization": "Bearer " + binding.webhook_secret}, max_response_bytes=65536)
        state = "unknown"
        if response.status == 200:
            state = "accepted"
        elif 400 <= response.status < 500:
            state = "rejected"
    except webhook_transport.CallbackEndpointError:
        state = "unknown"
    with transaction.atomic():
        event = timeline.messages().select_for_update().get(pk=event.pk)
        # A callback can arrive before Grok sends its HTTP response.
        if event.payload["state"] == "replied":
            return timeline.receipt(event)
        event.payload = {**event.payload, "state": state}
        event.save(update_fields=["payload"])
    if state != "accepted":
        if state == "rejected":
            raise RoutineUnavailable("Grok declined the routine trigger. Check the webhook configuration.")
        raise RoutineUnavailable()
    return timeline.receipt(event)


def reply(scope, request_id, text):
    """Deposit one reply against a live, authenticated, outstanding turn."""
    unavailable = "This message is unavailable for a reply."
    if not isinstance(request_id, str) or not TURN_ID.fullmatch(request_id):
        raise PermissionDenied(unavailable)
    check_text(text)
    with transaction.atomic():
        binding = grok_routine_link.callback_binding(scope)
        if not binding:
            raise PermissionDenied(unavailable)
        timeline = _timeline(binding)
        event = timeline.messages().select_for_update().filter(
            event_type="message.request", occurred_at__gte=timezone.now() - TURN_TTL,
            payload__request_digest=hashlib.sha256(request_id.encode()).hexdigest()).first()
        if event is None or event.payload["state"] == "rejected":
            raise PermissionDenied(unavailable)
        timeline.store_reply(event, text)
        return binding


def _visible_messages():
    # A rejected or unconfirmed trigger is never visible or eligible for annotation.
    return Q(payload__state__in=["accepted", "replied"]) | Q(event_type="message.reply")


def react(binding, reaction_to, emoji, transaction_id):
    """Record a private owner reaction without triggering the Grok routine."""
    with transaction.atomic():
        grok_routine_link.require_current(binding)
        return _timeline(binding).react(reaction_to, emoji, transaction_id, visible=_visible_messages())


def recent_messages(binding, before=None, rich=False):
    timeline = _timeline(binding)
    limit = dot_timeline.PAGE_SIZE if rich else dot_timeline.LEGACY_PAGE_SIZE
    return timeline.history(binding.revision, before, rich, limit, visible=_visible_messages())


@transaction.atomic
def read_reply(binding, event_id):
    """Read the correlated answer only while the owner's private binding is current."""
    grok_routine_link.require_current(binding)
    return _timeline(binding).reply_for(event_id)
