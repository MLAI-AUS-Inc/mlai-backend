"""Text-only, owner-scoped DM transport for an explicitly provisioned Grok routine."""

import base64
from datetime import timedelta
import hashlib
import json
import re
import secrets

from cryptography.fernet import Fernet, InvalidToken
from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from . import dot_matrix, dot_timeline, grok_routine_link, webhook_transport
from .models import AgentEvent

SOURCE = "grok-private-dm"
TURN_TTL = timedelta(minutes=30)
TURN_ID = re.compile(r"[A-Za-z0-9_-]{43}")
CURSOR_SALT = "agent_runtime.grok_routine.before.v1"


class RoutineUnavailable(APIException):
    status_code = 503
    default_detail = "Grok routine delivery could not be confirmed. Check this DM before sending again."


def _resource(binding):
    # This namespace is never a selectable agent subscription or grant resource.
    return f"grok-private:{binding.installation.pk}:{binding.revision}"


def _digest(namespace, value):
    return salted_hmac("mlai.grok-routine." + namespace, value, algorithm="sha256")


def _cipher(resource):
    return Fernet(base64.urlsafe_b64encode(_digest("transcript", resource).digest()))


def _check_text(text):
    try:
        if isinstance(text, str) and text.strip() and "\x00" not in text and len(text.encode()) <= 12000:
            return
    except UnicodeEncodeError:
        pass
    raise ValidationError("Enter a message of up to 12,000 bytes.")


def _event_defaults(resource, text, actor_kind, event_type):
    encrypted = _cipher(resource).encrypt(text.encode()).decode("ascii")
    return {"resource": resource, "actor_kind": actor_kind, "event_type": event_type,
            "payload_hash": _digest("text", resource + "\0" + text).hexdigest(),
            "occurred_at": timezone.now(), "payload": {"encrypted": encrypted}}


def _messages(resource):
    return AgentEvent.objects.filter(source=SOURCE, resource=resource)


def _receipt(event):
    return {"event_id": f"$grok-{event.pk}"}


def send_text(binding, text, transaction_id):
    _check_text(text)
    if not isinstance(transaction_id, str) or not dot_matrix.TXN_ID.fullmatch(transaction_id):
        raise ValidationError("Invalid message transaction ID.")
    resource = _resource(binding)
    key = _digest("transaction", resource + "\0" + transaction_id).hexdigest()
    request_id = secrets.token_urlsafe(32)
    defaults = _event_defaults(resource, text, "human", "message.request")
    defaults["payload"].update(state="submitting", request_digest=hashlib.sha256(request_id.encode()).hexdigest())
    # Commit the correlation before HTTPS. A fast bot can reply during the POST.
    with transaction.atomic():
        grok_routine_link.require_current(binding)
        event, created = AgentEvent.objects.get_or_create(source=SOURCE, source_event_id="out-" + key, defaults=defaults)
    if not created:
        if event.resource != resource or not secrets.compare_digest(event.payload_hash, defaults["payload_hash"]):
            raise ValidationError("This message transaction ID is already in use.")
        if event.payload["state"] in {"accepted", "replied"}:
            return _receipt(event)
        # Never replay an ambiguous trigger. Grok does not document an idempotency key.
        raise RoutineUnavailable()

    body = json.dumps({"request_id": request_id, "message": text}, ensure_ascii=False).encode()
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
        event = _messages(resource).select_for_update().get(pk=event.pk)
        # A callback can arrive before Grok sends its HTTP response.
        if event.payload["state"] == "replied":
            return _receipt(event)
        event.payload = {**event.payload, "state": state}
        event.save(update_fields=["payload"])
    if state != "accepted":
        if state == "rejected":
            raise RoutineUnavailable("Grok declined the routine trigger. Check the webhook configuration.")
        raise RoutineUnavailable()
    return _receipt(event)


def reply(scope, request_id, text):
    """Deposit one reply against a live, authenticated, outstanding turn."""
    unavailable = "This message is unavailable for a reply."
    if not isinstance(request_id, str) or not TURN_ID.fullmatch(request_id):
        raise PermissionDenied(unavailable)
    _check_text(text)
    with transaction.atomic():
        binding = grok_routine_link.callback_binding(scope)
        if not binding:
            raise PermissionDenied(unavailable)
        resource = _resource(binding)
        event = _messages(resource).select_for_update().filter(
            event_type="message.request", occurred_at__gte=timezone.now() - TURN_TTL,
            payload__request_digest=hashlib.sha256(request_id.encode()).hexdigest()).first()
        if event is None or event.payload["state"] == "rejected":
            raise PermissionDenied(unavailable)
        defaults = _event_defaults(resource, text, "agent", "message.reply")
        defaults["chain_id"] = event.chain_id
        defaults["payload"]["reply_to"] = _receipt(event)["event_id"]
        saved, created = AgentEvent.objects.get_or_create(
            source=SOURCE, source_event_id="reply-" + event.source_event_id.removeprefix("out-"), defaults=defaults)
        if not created and (saved.resource != resource or not secrets.compare_digest(saved.payload_hash, defaults["payload_hash"])):
            raise PermissionDenied(unavailable)
        if created:
            event.payload = {**event.payload, "state": "replied"}
            event.save(update_fields=["payload"])


def recent_messages(binding, before=None, rich=False):
    resource = _resource(binding)
    # The composer reports rejected or unconfirmed sends as errors. Publish the
    # owner message to history only with a confirmed trigger or an actual reply.
    events = _messages(resource).filter(Q(payload__state__in=["accepted", "replied"]) | Q(event_type="message.reply"))
    if before is not None:
        try:
            if not isinstance(before, str) or len(before) > 2048:
                raise ValueError
            rev, first_id = signing.loads(before, salt=CURSOR_SALT, max_age=86400)
            if rev != binding.revision or type(first_id) is not int or first_id < 1:
                raise ValueError
        except (ValueError, TypeError, signing.BadSignature):
            raise ValidationError("This conversation history cursor is no longer valid.") from None
        events = events.filter(pk__lt=first_id)
    limit = dot_timeline.PAGE_SIZE if rich else dot_timeline.LEGACY_PAGE_SIZE
    rows = list(events.order_by("-pk")[:limit + 1])
    messages = []
    cipher = _cipher(resource)
    for event in reversed(rows[:limit]):
        try:
            text = cipher.decrypt(event.payload["encrypted"].encode("ascii")).decode()
        except (ValueError, KeyError, InvalidToken, UnicodeError):
            raise RoutineUnavailable("Conversation history is unavailable.") from None
        item = {"id": _receipt(event)["event_id"], "sender": "dot" if event.actor_kind == "agent" else "owner",
                "at": int(event.occurred_at.timestamp() * 1000), "text": text}
        if rich:
            item["kind"] = "text"
            if event.event_type == "message.reply":
                item["reply_to"] = event.payload["reply_to"]
        messages.append(item)
    result = {"messages": messages}
    if rich:
        cursor = signing.dumps([binding.revision, rows[limit - 1].pk], salt=CURSOR_SALT) if len(rows) > limit else None
        result.update(binding_revision=binding.revision, next_cursor=cursor)
    return result
