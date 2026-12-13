"""Scheduler stage: send article paragraphs to a founder's Dot and read its reply.

Runs inside ``run_agent_scheduler`` (one serial loop shared with Dot mentions),
so it claims one request at a time by lease, commits, and only then talks to
Matrix: no database lock is held across a network call. Parts are sent one at
a time; the next part goes out when the Dot has finished answering the last.

Stopping rules: any approval poll, hand-off card, or task that needs input,
failed or was interrupted after the request ends it as failed. The worker
never answers a poll for the founder. See article_voice_reshape.py.
"""

import hashlib
import json
import logging
import re
import time
import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import article_voice_reshape as reshape

logger = logging.getLogger(__name__)

LEASE_SECONDS = 60
PAGE_LIMIT = 50
MAX_PAGES = 6
STOP_TASK_STATES = {"needsInput", "failed", "interrupted"}
MARKER = re.compile(r"\[\[(\d{1,3})\]\]")


class Stop(Exception):
    """The agent did something other than answer: end the request."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def dispatch(*, limit=3, budget_seconds=20):
    from .models import ArticleVoiceReshape
    if not reshape.enabled():
        return 0
    started, processed, seen = time.monotonic(), 0, []
    for _ in range(limit):
        if time.monotonic() - started > budget_seconds:
            break
        row = claim(exclude=seen)
        if row is None:
            break
        seen.append(row.pk)
        try:
            advance(row)
        except Stop as stop:
            _save(row, state="failed", reason=stop.reason, release=True)
        except Exception as exc:  # the bridge is down or changed; retry next tick until the deadline
            logger.warning("article_voice_reshape_retry request=%s error=%s", row.request_id, type(exc).__name__)
            _save(row, release=True)
        processed += 1
    # Requests whose Content Factory run stopped waiting must not stay active.
    ArticleVoiceReshape.objects.filter(state__in=ArticleVoiceReshape.ACTIVE_STATES,
                                       deadline_at__lt=timezone.now() - timedelta(minutes=5)).update(
        state="timed_out", reason="no_reply_in_time", lease_token=None, updated_at=timezone.now())
    return processed


def claim(exclude=()):
    from django.db.models import Q
    from .models import ArticleVoiceReshape
    now = timezone.now()
    with transaction.atomic():
        row = (ArticleVoiceReshape.objects.select_for_update(skip_locked=True)
               .filter(state__in=ArticleVoiceReshape.ACTIVE_STATES)
               .filter(Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lt=now))
               .exclude(pk__in=list(exclude))
               .order_by("updated_at", "pk").first())
        if row is None:
            return None
        row.lease_token = uuid.uuid4()
        row.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
        ArticleVoiceReshape.objects.filter(pk=row.pk).update(
            lease_token=row.lease_token, lease_expires_at=row.lease_expires_at)
    return row


def _save(row, *, release=False, **fields):
    from .models import ArticleVoiceReshape
    if release:
        fields.update(lease_token=None, lease_expires_at=None)
    updated = ArticleVoiceReshape.objects.filter(pk=row.pk, lease_token=row.lease_token).update(
        updated_at=timezone.now(), **fields)
    for key, value in fields.items():
        setattr(row, key, value)
    return bool(updated)


def _binding(row):
    from agent_runtime import bridge_signin, dot_matrix
    installation = row.installation
    if (installation is None or installation.owner_id != row.user_id or not installation.is_active
            or installation.state != "active"):
        raise Stop("agent_unavailable")
    if bridge_signin.connection(installation) != "connected":
        raise Stop("agent_signed_out")
    binding = dot_matrix.configured_binding(installation)
    if binding is None:
        raise Stop("agent_unavailable")
    binding.verify_room()
    return binding


def transaction_id(row, index):
    return hashlib.sha256(f"{row.request_id}:{index}".encode()).hexdigest()[:48]


def advance(row):
    from agent_runtime import dot_matrix
    if timezone.now() >= row.deadline_at:
        _save(row, state="timed_out", reason="no_reply_in_time", release=True)
        return
    binding = _binding(row)
    while row.current_part < len(row.parts):
        index = row.current_part
        part = row.parts[index]
        sent = list(row.sent_event_ids or [])
        if len(sent) <= index:
            receipt = dot_matrix.send_text(binding, part["text"], transaction_id(row, index))
            sent.append(receipt["event_id"])
            if not _save(row, state="waiting", sent_event_ids=sent):
                return
        reply = read_reply(binding, sent[index], part["marker"])
        if reply is None:
            _save(row, release=True)
            return
        paragraphs = parse_reply(reply, part)
        if not paragraphs:
            raise Stop("reply_without_markers")
        replies = {**(row.replies or {}), **paragraphs}
        if not _save(row, replies=replies, current_part=index + 1):
            return
    _save(row, state="answered", reason="", release=True)


def _event_text(binding, event, latest):
    from agent_runtime import dot_timeline
    content = dot_timeline._applied_content(binding, event, latest)
    meta = dot_timeline.presentation(content)
    if meta.get("kind") == "handoff":
        raise Stop("agent_handed_off")
    if meta.get("kind") == "task" and meta.get("status") in STOP_TASK_STATES:
        raise Stop("agent_task_" + str(meta.get("status")))
    if content.get("msgtype") in ("m.text", "m.notice") and isinstance(content.get("body"), str):
        return content["body"]
    return ""


def read_reply(binding, request_event_id, marker):
    """The Dot's full reply to one part, once it ends with its end marker.

    Pages backwards from the newest event until the part's own message, so a
    long or streamed reply is read whole. Streamed edits are folded the same
    way the Dot conversation screen folds them.
    """
    from agent_runtime import dot_matrix
    events, token, found = [], None, False
    for _ in range(MAX_PAGES):
        params = {"dir": "b", "limit": PAGE_LIMIT}
        if token:
            params["from"] = token
        page = binding.room_request("GET", "messages", params=params)
        chunk = page.get("chunk")
        if not isinstance(chunk, list) or len(chunk) > PAGE_LIMIT:
            raise dot_matrix.BridgeUnavailable()
        for event in chunk:
            if isinstance(event, dict) and event.get("event_id") == request_event_id:
                found = True
                break
            if binding.accepts(event):
                events.append(event)
        next_token = page.get("end")
        if found or not chunk or not isinstance(next_token, str) or next_token == token:
            break
        token = next_token
    if not found:
        return None
    events.reverse()
    latest = {}
    for event in events:
        relation = event["content"].get("m.relates_to")
        if isinstance(relation, dict) and relation.get("rel_type") == "m.replace" and isinstance(relation.get("event_id"), str):
            latest[event["sender"], relation["event_id"]] = event
    texts = []
    for event in events:
        if event["sender"] != binding.dot:
            continue
        if event["type"] == dot_matrix.POLL_START:
            raise Stop("agent_asked_for_approval")
        if event["type"] != "m.room.message":
            continue
        relation = event["content"].get("m.relates_to")
        if isinstance(relation, dict) and relation.get("rel_type") == "m.replace":
            continue
        unsigned = event.get("unsigned")
        if isinstance(unsigned, dict) and unsigned.get("redacted_because"):
            continue
        text = _event_text(binding, event, latest)
        if text.strip():
            texts.append(text)
    whole = "\n".join(texts)
    end = f"[[END {marker}]]"
    position = whole.find(end)
    return whole[:position] if position >= 0 else None


def parse_reply(text, part):
    """Paragraphs by Content Factory key; text outside known markers is dropped."""
    expected = {str(number) for number in part["numbers"]}
    found = {}
    matches = list(MARKER.finditer(text))
    for index, match in enumerate(matches):
        number = match.group(1)
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = " ".join(text[match.end():end].split())
        if number in expected and body and number not in found:
            found[number] = body[:reshape.MAX_PARAGRAPH_CHARS]
    return {part["keys"][number]: body for number, body in found.items()}


def describe(row):
    """A compact line for logs and the admin, never the paragraphs themselves."""
    return json.dumps({"request": row.request_id, "state": row.state, "reason": row.reason,
                       "part": row.current_part, "parts": len(row.parts or [])})
