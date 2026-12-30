"""Encrypted owner DM records shared by the webhook and pull-based text transports."""

import base64
from dataclasses import dataclass
from functools import cached_property
import hashlib
import re
import secrets

from cryptography.fernet import Fernet, InvalidToken
from django.core import signing
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from . import dot_matrix
from .models import AgentEvent
from .native_reactions import is_emoji, validate_reaction

# A request MLAI wrote because the owner pressed its button, never typed chat text.
# Only the server sets it, so a connector may treat it as the owner's own go-ahead.
OWNER_REQUESTS = frozenset({"monthly_update"})

TURN_ID = re.compile(r"[A-Za-z0-9_-]{43}")


class HistoryUnavailable(APIException):
    status_code = 503
    default_detail = "Conversation history is unavailable."


def check_text(text):
    try:
        if isinstance(text, str) and text.strip() and "\x00" not in text and len(text.encode()) <= 12000:
            return
    except UnicodeEncodeError:
        pass
    raise ValidationError("Enter a message of up to 12,000 bytes.")


@dataclass(frozen=True)
class PrivateTimeline:
    """Bind every encrypted record, retry key and lookup to one authorized DM revision."""

    source: str
    resource: str
    key_namespace: str
    event_prefix: str
    cursor_salt: str
    unavailable: type[APIException] = HistoryUnavailable

    def _digest(self, namespace, value):
        return salted_hmac(self.key_namespace + namespace, value, algorithm="sha256")

    @cached_property
    def _cipher(self):
        return Fernet(base64.urlsafe_b64encode(self._digest("transcript", self.resource).digest()))

    def _defaults(self, text, actor_kind, event_type):
        encrypted = self._cipher.encrypt(text.encode()).decode("ascii")
        return {"resource": self.resource, "actor_kind": actor_kind, "event_type": event_type,
                "payload_hash": self._digest("text", self.resource + "\0" + text).hexdigest(),
                "occurred_at": timezone.now(), "payload": {"encrypted": encrypted}}

    def messages(self):
        return AgentEvent.objects.filter(source=self.source, resource=self.resource)

    def receipt(self, event):
        return {"event_id": f"{self.event_prefix}{event.pk}"}

    def transaction_key(self, text, transaction_id):
        check_text(text)
        if not isinstance(transaction_id, str) or not dot_matrix.TXN_ID.fullmatch(transaction_id):
            raise ValidationError("Invalid message transaction ID.")
        return "out-" + self._digest("transaction", self.resource + "\0" + transaction_id).hexdigest()

    def store_request(self, source_id, text, request_id, state, owner_request=None):
        """Run under the caller's installation lock after rechecking current authority."""
        defaults = self._defaults(text, "human", "message.request")
        defaults["payload"].update(state=state, request_digest=hashlib.sha256(request_id.encode()).hexdigest())
        if owner_request is not None:
            if owner_request not in OWNER_REQUESTS:
                raise ValueError("Unknown owner request.")
            defaults["payload"]["owner_request"] = owner_request
        event, created = AgentEvent.objects.get_or_create(
            source=self.source, source_event_id=source_id, defaults=defaults)
        if not created and (event.resource != self.resource or not secrets.compare_digest(
                event.payload_hash, defaults["payload_hash"])):
            raise ValidationError("This message transaction ID is already in use.")
        return event, created

    def store_reply(self, event, text):
        """Attach exactly one reply to the caller's locked and authorized request."""
        defaults = self._defaults(text, "agent", "message.reply")
        defaults["chain_id"] = event.chain_id
        defaults["payload"]["reply_to"] = self.receipt(event)["event_id"]
        saved, created = AgentEvent.objects.get_or_create(source=self.source,
            source_event_id="reply-" + event.source_event_id.removeprefix("out-"), defaults=defaults)
        if not created and (saved.resource != self.resource or not secrets.compare_digest(
                saved.payload_hash, defaults["payload_hash"])):
            raise PermissionDenied("This message is unavailable for a reply.")
        if created:
            event.payload = {**event.payload, "state": "replied"}
            event.save(update_fields=["payload"])

    def _reaction_cipher(self, event):
        # Keep reactions separate from the text the connector is allowed to read.
        key = self._digest("reaction", f"{self.resource}\0{event.pk}").digest()
        return Fernet(base64.urlsafe_b64encode(key))

    def _reaction(self, event):
        value = event.payload.get("reaction")
        if value is None:
            return ""
        try:
            emoji = self._reaction_cipher(event).decrypt(value.encode("ascii")).decode()
        except (AttributeError, TypeError, ValueError, InvalidToken, UnicodeError):
            raise self.unavailable("Conversation history is unavailable.") from None
        if not is_emoji(emoji):
            raise self.unavailable("Conversation history is unavailable.")
        return emoji

    def react(self, event_id, emoji, transaction_id, *, visible=None):
        """Set or remove the owner's private annotation under the caller's installation lock."""
        validate_reaction(emoji, transaction_id)
        key = event_id.removeprefix(self.event_prefix) if (
            isinstance(event_id, str) and event_id.startswith(self.event_prefix)) else ""
        if not re.fullmatch("[1-9][0-9]{0,18}", key) or int(key) > 2**63 - 1:
            raise ValidationError("Invalid private message.")
        events = self.messages()
        if visible is not None:
            events = events.filter(visible)
        event = events.select_for_update().filter(pk=int(key)).first()
        if event is None or (event.actor_kind, event.event_type) not in (
                ("agent", "message.reply"), ("human", "message.request")):
            raise PermissionDenied("This private message is unavailable.")

        # Keep a bounded retry window so a delayed retry can't undo a newer
        # reaction. Neither transaction IDs nor previous emoji are stored.
        txn = self._digest("reaction-txn", f"{self.resource}\0{event.pk}\0{transaction_id}").hexdigest()
        digest = self._digest("reaction-value", txn + "\0" + emoji).hexdigest()
        recent = event.payload.get("reaction_receipts", [])
        for previous, value in recent:
            if previous == txn:
                if not secrets.compare_digest(value, digest):
                    raise ValidationError("This reaction transaction ID is already in use.")
                return {"emoji": self._reaction(event)}
        payload = {**event.payload, "reaction_receipts": [*recent[-7:], [txn, digest]]}
        if emoji:
            payload["reaction"] = self._reaction_cipher(event).encrypt(emoji.encode()).decode("ascii")
        else:
            payload.pop("reaction", None)
        event.payload = payload
        event.save(update_fields=["payload"])
        return {"emoji": emoji}

    def reply_for(self, event_id):
        """Read only the final agent reply to this exact owner request in this DM revision."""
        if not isinstance(event_id, str) or not event_id.startswith(self.event_prefix):
            raise PermissionDenied("The private conversation changed.")
        key = event_id.removeprefix(self.event_prefix)
        if not re.fullmatch("[1-9][0-9]{0,18}", key):
            raise PermissionDenied("Invalid private message.")
        request = self.messages().filter(pk=int(key), actor_kind="human", event_type="message.request").first()
        if request is None or request.payload.get("state") in {"retired", "rejected"}:
            raise PermissionDenied("The private request is no longer available.")
        if request.payload.get("state") != "replied":
            return None
        reply = self.messages().filter(
            source_event_id="reply-" + request.source_event_id.removeprefix("out-"),
            chain_id=request.chain_id, actor_kind="agent", event_type="message.reply",
            payload__reply_to=event_id).first()
        if reply is None:
            raise self.unavailable()
        return self.decrypt(reply)

    def decrypt(self, event):
        try:
            return self._cipher.decrypt(event.payload["encrypted"].encode("ascii")).decode()
        except (AttributeError, TypeError, ValueError, KeyError, InvalidToken, UnicodeError):
            raise self.unavailable("Conversation history is unavailable.") from None

    def history(self, revision, before, rich, limit, *, visible=None):
        """Render only the caller's visible records, preserving the signed pagination contract."""
        events = self.messages()
        if visible is not None:
            events = events.filter(visible)
        if before is not None:
            try:
                if not isinstance(before, str) or len(before) > 2048:
                    raise ValueError
                rev, first_id = signing.loads(before, salt=self.cursor_salt, max_age=86400)
                if rev != revision or type(first_id) is not int or first_id < 1:
                    raise ValueError
            except (ValueError, TypeError, signing.BadSignature):
                raise ValidationError("This conversation history cursor is no longer valid.") from None
            events = events.filter(pk__lt=first_id)
        rows = list(events.order_by("-pk")[:limit + 1])
        messages = []
        for event in reversed(rows[:limit]):
            item = {"id": self.receipt(event)["event_id"], "sender": "dot" if event.actor_kind == "agent" else "owner",
                    "at": int(event.occurred_at.timestamp() * 1000), "text": self.decrypt(event)}
            if rich:
                item["kind"] = "text"
                if emoji := self._reaction(event):
                    item["my_reaction"] = emoji
                if event.event_type == "message.reply":
                    item["reply_to"] = event.payload["reply_to"]
            messages.append(item)
        result = {"messages": messages}
        if rich:
            cursor = signing.dumps([revision, rows[limit - 1].pk], salt=self.cursor_salt) if len(rows) > limit else None
            result.update(binding_revision=revision, next_cursor=cursor)
        return result
