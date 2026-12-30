"""Encrypted, pull-based private text DMs for an owner's Muse or Claude Duet connector."""

import base64
from datetime import timedelta
import hashlib
import secrets

from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import PermissionDenied

from . import dot_timeline, private_inbox_link
from .private_dm_timeline import TURN_ID, PrivateTimeline, check_text

SOURCE = "private-inbox"
TURN_TTL = timedelta(hours=24)
CURSOR_SALT = "agent_runtime.private_inbox.before.v1."
UNAVAILABLE = "This private message is unavailable."


def _timeline(binding):
    installation = binding.installation
    if installation.app_id not in {"meta-muse", "claude-duet"}:
        raise PermissionDenied(UNAVAILABLE)
    # Leading underscore deliberately excludes this namespace from grant resources
    # and event subscriptions. The channel and consent are bound into the revision.
    resource = f"_private-inbox:{installation.app_id}:{installation.pk}:{binding.revision}"
    return PrivateTimeline(SOURCE, resource, "mlai.private-inbox.", "$inbox-", CURSOR_SALT + resource)


def _request_id(resource, source_event_id):
    # Rebuild the same opaque handle on each poll without storing it in plaintext.
    mac = salted_hmac("mlai.private-inbox.turn", resource + "\0" + source_event_id, algorithm="sha256")
    return base64.urlsafe_b64encode(mac.digest()).rstrip(b"=").decode("ascii")


def _requests(timeline):
    now = timezone.now()
    return timeline.messages().select_for_update().filter(
        actor_kind="human", event_type="message.request",
        occurred_at__gt=now - TURN_TTL, occurred_at__lte=now)


def send_text(binding, text, transaction_id, owner_request=None):
    """Queue the owner's text once. The receipt acknowledges storage, not a provider read."""
    timeline = _timeline(binding)
    source_id = timeline.transaction_key(text, transaction_id)
    request_id = _request_id(timeline.resource, source_id)
    with transaction.atomic():
        private_inbox_link.require_current(binding)
        event, _ = timeline.store_request(source_id, text, request_id, "pending", owner_request)
        return timeline.receipt(event)


def react(binding, reaction_to, emoji, transaction_id):
    """Record a private owner reaction without queuing a connector request."""
    with transaction.atomic():
        private_inbox_link.require_current(binding)
        return _timeline(binding).react(reaction_to, emoji, transaction_id)


def _callback_timeline(scope):
    binding = private_inbox_link.callback_binding(scope)
    if binding is None:
        raise PermissionDenied(UNAVAILABLE)
    return _timeline(binding)


@transaction.atomic
def next_message(scope):
    """Return the oldest unanswered turn without consuming it or exposing the transcript."""
    timeline = _callback_timeline(scope)
    event = _requests(timeline).filter(payload__state="pending").order_by("pk").first()
    if event is None:
        return None
    turn = {"request_id": _request_id(timeline.resource, event.source_event_id),
            "text": timeline.decrypt(event)}
    if event.payload.get("owner_request"):
        turn["owner_request"] = event.payload["owner_request"]
    return turn


def reply(scope, request_id, text):
    """Accept a single correlated reply, including a retry of that exact reply."""
    if not isinstance(request_id, str) or not TURN_ID.fullmatch(request_id):
        raise PermissionDenied(UNAVAILABLE)
    check_text(text)
    with transaction.atomic():
        binding = private_inbox_link.callback_binding(scope)
        if not binding:
            raise PermissionDenied(UNAVAILABLE)
        timeline = _timeline(binding)
        event = _requests(timeline).filter(payload__state__in=["pending", "replied"],
            payload__request_digest=hashlib.sha256(request_id.encode()).hexdigest()).first()
        if event is None or not secrets.compare_digest(_request_id(timeline.resource, event.source_event_id), request_id):
            raise PermissionDenied(UNAVAILABLE)
        timeline.store_reply(event, text)
        return binding


@transaction.atomic
def recent_messages(binding, before=None, rich=False):
    """Show queued and answered turns only in the owner's current private DM."""
    private_inbox_link.require_current(binding)
    timeline = _timeline(binding)
    limit = dot_timeline.PAGE_SIZE if rich else dot_timeline.LEGACY_PAGE_SIZE
    return timeline.history(binding.revision, before, rich, limit)


def retire_requests(binding):
    """Preserve history while retiring both live requests and old retry handles."""
    for event in _requests(_timeline(binding)).filter(payload__state__in=["pending", "replied"]):
        event.payload = {**event.payload, "state": "retired"}
        event.save(update_fields=["payload"])


@transaction.atomic
def read_reply(binding, event_id):
    """Read the correlated answer only while the owner's private binding is current."""
    private_inbox_link.require_current(binding)
    return _timeline(binding).reply_for(event_id)
