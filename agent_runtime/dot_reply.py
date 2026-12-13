"""Read what the owner's Dot wrote after one message MLAI sent in its private room.

Shared by features that send a Dot a request and wait for its chat reply
(Pulse drafts that save from the reply; ported from the article voice reshape
reader). The room must already be verified (``dot_matrix.available_room``).

Only events from the binding's Dot count. The owner's own messages, and
anything else in the room, never become reply text. Streamed replies are
folded the way the Dot conversation screen folds them: the newest
same-sender replacement of a message wins.
"""

from dataclasses import dataclass

from . import dot_matrix as matrix
from . import dot_timeline

PAGE_LIMIT = 50
# A streamed reply arrives as one message plus many replacement events; page
# far enough back to reach the request behind a long one, and no further.
MAX_PAGES = 12
# Task states that mean the Dot stopped and waits for the owner in ChatGPT.
STOP_TASK_STATES = frozenset({"needsInput", "failed", "interrupted"})


class ReplyTooLong(Exception):
    """The Dot's text after the request is over the caller's size cap."""


class RequestMissing(Exception):
    """The request message is not in the room's recent history any more."""


@dataclass(frozen=True)
class Reply:
    """The Dot's folded text after the request, and whether it now waits for the owner.

    ``blocked`` is set when the Dot's latest item is an approval poll, a hand-off
    card, or a task that needs input, failed or was interrupted: "approval",
    "handoff" or "task_<status>". Text written before that item is still in
    ``text``.
    """

    text: str
    blocked: str | None


def _events_after(binding, request_event_id):
    """Accepted events newer than the request, oldest first."""
    events, token = [], None
    for _ in range(MAX_PAGES):
        params = {"dir": "b", "limit": PAGE_LIMIT}
        if token:
            params["from"] = token
        page = binding.room_request("GET", "messages", params=params)
        chunk = page.get("chunk")
        if not isinstance(chunk, list) or len(chunk) > PAGE_LIMIT:
            raise matrix.BridgeUnavailable()
        for event in chunk:
            if isinstance(event, dict) and event.get("event_id") == request_event_id:
                events.reverse()
                return events
            if binding.accepts(event):
                events.append(event)
        next_token = page.get("end")
        if not chunk or not isinstance(next_token, str) or next_token == token:
            raise RequestMissing()
        token = next_token
    # Hundreds of events since the request: far longer than any draft reply.
    raise ReplyTooLong()


def _blocking(meta, event):
    if event["type"] == matrix.POLL_START:
        return "approval"
    if meta.get("kind") == "handoff":
        return "handoff"
    if meta.get("kind") == "task" and meta.get("status") in STOP_TASK_STATES:
        return "task_" + str(meta["status"])
    return None


def read_after(binding, request_event_id, *, max_bytes):
    """The Dot's reply to ``request_event_id`` so far, folded and joined by newlines."""
    events = _events_after(binding, request_event_id)
    latest = {}
    for event in events:
        relation = event["content"].get("m.relates_to")
        if isinstance(relation, dict) and relation.get("rel_type") == "m.replace" and isinstance(relation.get("event_id"), str):
            latest[event["sender"], relation["event_id"]] = event
    texts, size, blocked = [], 0, None
    for event in events:
        if event["sender"] != binding.dot:
            continue
        if event["type"] not in ("m.room.message", matrix.POLL_START):
            continue
        relation = event["content"].get("m.relates_to")
        if isinstance(relation, dict) and relation.get("rel_type") == "m.replace":
            continue
        unsigned = event.get("unsigned")
        if isinstance(unsigned, dict) and unsigned.get("redacted_because"):
            continue
        content = dot_timeline._applied_content(binding, event, latest)
        meta = dot_timeline.presentation(content)
        # The latest item decides: anything the Dot does after raising a
        # question (more text, a task that carried on) means it moved on.
        blocked = _blocking(meta, event)
        if blocked or meta.get("kind") == "task":
            continue
        body = content.get("body")
        if content.get("msgtype") not in ("m.text", "m.notice") or not isinstance(body, str) or not body.strip():
            continue
        size += len(body.encode("utf-8", "replace")) + 1
        if size > max_bytes:
            raise ReplyTooLong()
        texts.append(body)
    return Reply("\n".join(texts), blocked)
