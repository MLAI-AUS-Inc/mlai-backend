"""Native message relationships in the owner's verified ChatGPT Dot room."""

from urllib.parse import quote

from rest_framework.exceptions import PermissionDenied, ValidationError

from . import dot_matrix as matrix
from .native_reactions import is_emoji


def supports_reactions(binding):
    """The legacy desktop companion relays text only, even in a Matrix room."""
    return binding.app_id == "openai-dot" and binding.act_as == binding.human


def _visible(event):
    unsigned = event.get("unsigned", {})
    return ("state_key" not in event and isinstance(unsigned, dict)
            and "redacted_because" not in unsigned and bool(event["content"]))


def require_target(binding, event_id, *, reaction=False):
    """Resolve one original timeline event through the current binding, never another room."""
    if (binding.app_id != "openai-dot" or not isinstance(event_id, str)
            or not matrix.EVENT_ID.fullmatch(event_id) or not event_id.isprintable()):
        raise ValidationError("Choose a message in this conversation.")
    event = binding.room_request("GET", f"event/{quote(event_id, safe='')}", allow_missing=True)
    if (not binding.accepts(event) or event["event_id"] != event_id or not _visible(event)
            or event["type"] != "m.room.message"):
        raise PermissionDenied("This message is unavailable.")
    content = event["content"]
    relation = content.get("m.relates_to")
    if "m.new_content" in content or isinstance(relation, dict) and relation.get("rel_type") == "m.replace":
        raise ValidationError("Choose the original message.")
    from .dot_timeline import room_message
    kind = room_message(binding, event, {})["kind"]
    if kind == "unsupported":
        raise ValidationError("Review this request in ChatGPT.")
    if reaction and kind == "task":
        raise ValidationError("This task does not support reactions.")


def _owner_annotation(binding, event):
    if (not binding.accepts(event) or event["type"] != "m.reaction"
            or event["sender"] not in (binding.human, binding.provider_owner) or not _visible(event)
            or not event["event_id"].isprintable()):
        return None
    relation = event["content"].get("m.relates_to")
    if (isinstance(relation, dict) and relation.get("rel_type") == "m.annotation"
            and isinstance(relation.get("event_id"), str) and matrix.EVENT_ID.fullmatch(relation["event_id"])
            and relation["event_id"] != event["event_id"] and is_emoji(relation.get("key"))):
        return relation
    return None


def hydrate(binding, page, events):
    """Fold newest-first annotations onto this page, carrying only off-page targets."""
    targets = {row["id"]: row for row in page["messages"]}
    other = {}
    for event in events:
        rel = _owner_annotation(binding, event)
        if rel:
            target = rel["event_id"]
            if target in targets:
                targets[target].setdefault("my_reaction", rel["key"])
            else:
                # A recent reaction to an older message often precedes the page
                # containing that message. Clients merge from newest to oldest.
                other.setdefault(target, rel["key"])
    if other:
        page["owner_reactions"] = other


def _remove(binding, reaction_id, transaction_id):
    path = f"redact/{quote(reaction_id, safe='')}/mlai-unreact-{transaction_id}"
    receipt = binding.room_request("PUT", path, body={})
    if not isinstance(receipt.get("event_id"), str) or not matrix.EVENT_ID.fullmatch(receipt["event_id"]):
        raise matrix.BridgeUnavailable()


def react(binding, event_id, emoji, transaction_id):
    """Change only the signed-in participant's emoji, without creating a chat turn."""
    if not supports_reactions(binding):
        raise ValidationError("This conversation does not support reactions.")
    require_target(binding, event_id, reaction=True)
    path = f"relations/{quote(event_id, safe='')}/m.annotation/m.reaction"
    result = binding.room_request("GET", path, params={"limit": 16})
    events = result.get("chunk")
    if not isinstance(events, list) or len(events) > 16 or result.get("next_batch"):
        raise matrix.BridgeUnavailable()
    existing = {}
    for event in events:
        rel = _owner_annotation(binding, event)
        if rel and rel["event_id"] == event_id:
            existing[event["event_id"]] = rel["key"]
    # The relations endpoint returns newest first. The bridge supports one
    # emoji per participant, but an older annotation may still await redaction.
    if emoji == next(iter(existing.values()), ""):
        return {"emoji": emoji}
    # Matrix rejects duplicate keys from the same sender. When reselecting an
    # old emoji, remove its stale annotation first. Never accept redaction IDs
    # from the caller or remove the other participant's reaction.
    for reaction_id, key in existing.items():
        if not emoji or key == emoji:
            _remove(binding, reaction_id, transaction_id)
    if emoji:
        binding.send("m.reaction", "mlai-reaction-" + transaction_id, {"m.relates_to": {
            "rel_type": "m.annotation", "event_id": event_id, "key": emoji,
        }})
    return {"emoji": emoji}
