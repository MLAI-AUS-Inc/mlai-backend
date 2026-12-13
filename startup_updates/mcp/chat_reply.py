"""Save a Pulse draft from the founder's own Dot's chat reply.

"Use <agent>" asks the founder's ChatGPT Dot to save through MLAI's tools
(save_narrative_draft). A Dot without MLAI's connector in its ChatGPT account
can only answer in chat, so MLAI sends the request itself and, when the Dot
answers in the marked format instead, reads that answer here:

    [[MLAI-DRAFT <code>]]
    [[SECTION summary]] ... [[SECTION coverageNotes]] ...
    [[END <code>]]

The reply is untrusted text. It is parsed into the same arguments the MCP
tool accepts, checked by the same validate_save (financial fields refused),
and only ever becomes a private needs_review revision the founder reviews.
A save the Dot made itself with the same requestId always wins.
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import date
from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from . import draft_task
from .tools import NARRATIVE_FIELDS, find_request, save_agent_draft, validate_save

logger = logging.getLogger(__name__)

# Narrative fields keep their save_narrative_draft names; then the two extras.
SECTION_ORDER = (*NARRATIVE_FIELDS, "sources", "coverageNotes")
LIST_SECTIONS = frozenset({"highlights", "challenges", "learnings", "next30Days", "asks"})
MAX_REPLY_BYTES = 30 * 1024
TICKET_SALT = "startup_updates.mcp.chat_reply.ticket.v1"
TICKET_MAX_AGE = 6 * 60 * 60
VIA = "chat_reply"
DOT_APP = "openai-dot"

SECTION = re.compile(r"\[\[\s*SECTION\s+([A-Za-z0-9_]{1,40})\s*\]\]")
BULLET = re.compile(r"^(?:[-*•‣–]\s+|\d{1,2}[.)]\s+)")
# Markdown dressing a chat app may put around a marker line.
DRESSING = "*_`> \t"


class Unreadable(Exception):
    """The reply is not a draft MLAI can save. ``reason`` is for the founder."""

    def __init__(self, code, reason):
        super().__init__(code)
        self.code = code
        self.reason = reason


def enabled():
    return bool(getattr(settings, "PULSE_AGENT_CHAT_REPLY_SAVE_ENABLED", False))


def require_enabled():
    if not enabled():
        raise NotFound("Saving your agent's chat reply is not switched on.")


# Parsing ---------------------------------------------------------------------

def _normalise(text):
    # Markdown renderers escape brackets; chat apps send CRLF.
    return text.replace("\r\n", "\n").replace("\\[", "[").replace("\\]", "]")


def draft_block(text, code):
    """The text between this request's start and end markers, or None before the end marker."""
    text = _normalise(text)
    end = re.search(r"\[\[\s*END\s+" + re.escape(code) + r"\s*\]\]", text)
    if end is None:
        return None
    starts = list(re.finditer(r"\[\[\s*MLAI-DRAFT\s+" + re.escape(code) + r"\s*\]\]", text[:end.start()]))
    if not starts:
        raise Unreadable("no_start", "The reply ended its draft without starting one.")
    return text[starts[-1].end():end.start()]


def _clean(value):
    # "**[[SECTION summary]]**" leaves its closing "**" at the start of the section.
    value = value.strip().strip(DRESSING).strip()
    # A placeholder copied from the request's template is no content.
    return "" if re.fullmatch(r"<[^<>\n]{1,160}>", value) else value


def _bullets(value):
    lines = []
    for line in value.split("\n"):
        line = BULLET.sub("", line.strip()).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _sources(value):
    sources = []
    for line in _bullets(value).split("\n"):
        if not line:
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 2 or len(parts) > 4 or not parts[0] or not parts[1]:
            raise Unreadable("bad_source", "A source line needs at least a provider and a title.")
        source = {"provider": parts[0], "title": parts[1]}
        # Optional details the chat got wrong are left out, as the tool asks
        # an agent to do, rather than refusing the whole draft.
        url = parts[2].strip("<>") if len(parts) > 2 else ""
        if url.startswith(("https://", "http://")) and not any(c.isspace() for c in url):
            source["url"] = url
        try:
            stamp = parse_datetime(parts[3]) if len(parts) > 3 and parts[3] else None
        except (ValueError, OverflowError):
            stamp = None
        if stamp is not None and not timezone.is_naive(stamp):
            source["occurredAt"] = parts[3]
        sources.append(source)
    return sources


def parse(block):
    """Sections from a draft block, by save_narrative_draft name."""
    matches = list(SECTION.finditer(block))
    if not matches:
        raise Unreadable("no_sections", "The reply had no draft sections.")
    sections = {}
    for index, match in enumerate(matches):
        name = match.group(1)
        if name not in SECTION_ORDER:
            raise Unreadable("unknown_section", f"The reply had a part MLAI doesn't accept: {name[:40]}.")
        if name in sections:
            raise Unreadable("duplicate_section", f"The reply had {name} twice.")
        end = matches[index + 1].start() if index + 1 < len(matches) else len(block)
        sections[name] = _clean(block[match.end():end])
    return sections


def arguments_for(sections, *, company_id, month, request_id, update_id=None, expected_revision=None):
    """The save_narrative_draft arguments the sections stand for."""
    narrative = {}
    for name in NARRATIVE_FIELDS:
        value = sections.get(name, "")
        value = _bullets(value) if name in LIST_SECTIONS else value
        if value:
            narrative[name] = value
    if not narrative.get("summary"):
        raise Unreadable("no_summary", "The reply had no summary.")
    arguments = {"companyId": str(company_id), "month": month, "requestId": request_id, "narrative": narrative}
    if sections.get("sources"):
        arguments["sources"] = _sources(sections["sources"])
    if sections.get("coverageNotes"):
        arguments["coverageNotes"] = sections["coverageNotes"]
    if update_id:
        arguments["updateId"] = update_id
        if expected_revision:
            arguments["expectedRevision"] = expected_revision
    try:
        validate_save(arguments)
    except ValidationError as exc:
        detail = exc.detail[0] if isinstance(exc.detail, list) and exc.detail else exc.detail
        raise Unreadable("invalid", str(detail)) from None
    return arguments


# The owner's Dot room ----------------------------------------------------------

def owner_room(user, installation_id, channel_id, public_key):
    """The owner's own Dot and its verified one-to-one room, checked as the Dot DM screen checks it."""
    from agent_runtime import bridge_signin, dot_matrix, native_sources
    from agent_runtime.models import AgentInstallation
    from agent_runtime.native_views import native_crypto_public_key
    native_sources.require_native()
    try:
        installation_id = UUID(str(installation_id))
    except (TypeError, ValueError, AttributeError):
        raise NotFound("This agent is unavailable.") from None
    installation = AgentInstallation.objects.filter(pk=installation_id, owner=user, app_id=DOT_APP).first()
    if installation is None:
        raise NotFound("This agent is unavailable.")
    if not isinstance(public_key, str) or not native_crypto_public_key(public_key):
        raise PermissionDenied("Use a verified MLAI Chat device.")
    native_sources.current_device(user, public_key=public_key)
    binding = dot_matrix.available_room(installation, channel_id)
    bridge_signin.require_connected(installation)
    return installation, binding


def _audit(event_type, **metadata):
    from agent_runtime import runtime
    try:
        runtime.audit(event_type, **metadata)
    except Exception:  # The audit row is a record; it must never lose the founder's draft.
        logger.exception("pulse_chat_reply_audit_failed event=%s", event_type)


# Send ----------------------------------------------------------------------------

def send(*, user, company, installation_id, channel_id, public_key, month, zone, reporting_zone, now, update=None):
    """Send the request to the owner's Dot and return the task plus a status ticket."""
    from agent_runtime import dot_matrix
    from startup_updates.models import StartupProfile
    installation, binding = owner_room(user, installation_id, channel_id, public_key)
    profile = StartupProfile.objects.filter(organization=company.organization).first()
    expected = update.current_revision_id if update is not None else None
    request_id = str(uuid4())
    task = draft_task.build_chat_task(company=company, profile=profile, month=month, zone=zone, now=now,
        reporting_zone=reporting_zone, update=update, expected_revision=expected, request_id=request_id)
    transaction_id = hashlib.sha256(("pulse-chat-reply:" + request_id).encode()).hexdigest()[:48]
    receipt = dot_matrix.send_text(binding, task["prompt"], transaction_id)
    ticket = {"u": user.pk, "c": str(company.pk), "i": str(installation.pk), "ch": str(channel_id),
        "r": request_id, "e": receipt["event_id"], "m": task["month"], "up": update.pk if update is not None else None,
        "x": expected, "k": task["code"]}
    _audit("pulse_chat_reply_requested", user_id=user.pk, company_id=str(company.pk), installation_id=str(installation.pk),
        request_id=request_id, event_id=receipt["event_id"], month=task["month"], update_id=ticket["up"])
    return {"prompt": task["prompt"], "month": task["month"], "windowStart": task["windowStart"], "windowEnd": task["windowEnd"],
        "requestId": request_id, "serviceName": task["serviceName"], "agentName": installation.name,
        "ticket": signing.dumps(ticket, salt=TICKET_SALT, compress=True)}


# Status --------------------------------------------------------------------------

def read_ticket(value, *, user, company):
    try:
        if not isinstance(value, str) or len(value) > 4096:
            raise ValueError
        ticket = signing.loads(value, salt=TICKET_SALT, max_age=TICKET_MAX_AGE)
        if not isinstance(ticket, dict):
            raise ValueError
    except (ValueError, TypeError, signing.BadSignature):
        raise ValidationError({"ticket": "This request has expired. Ask your agent again."}) from None
    if ticket.get("u") != user.pk or ticket.get("c") != str(company.pk):
        raise NotFound("This request is unavailable.")
    return ticket


def _saved(draft, via):
    return {"state": "saved", "updateId": draft.pk, "revisionId": draft.current_revision_id, "via": via,
        "reason": None, "code": None}


def _state(state, code=None, reason=None):
    return {"state": state, "code": code, "reason": reason, "updateId": None, "revisionId": None, "via": None}


NEEDS_YOU = {
    "approval": "{name} asked you something in ChatGPT.",
    "handoff": "{name} wants you to continue in ChatGPT.",
}


def status(*, user, company, ticket, public_key):
    """Where the request stands. Saves the reply once it is complete and readable."""
    from agent_runtime import dot_reply
    from startup_updates.revisions import RevisionConflict
    month = date.fromisoformat(ticket["m"] + "-01")
    request_id = ticket["r"]
    existing = find_request(company, month, request_id, ticket.get("up"))
    if existing is not None:
        via = ((existing.current_revision.structured_memo.get("_agent_provenance") or {}).get("via")
            if existing.current_revision_id else None) or "mcp"
        return _saved(existing, via if via == VIA else "mcp")
    installation, binding = owner_room(user, ticket["i"], ticket["ch"], public_key)
    name = installation.name or "Your agent"
    try:
        reply = dot_reply.read_after(binding, ticket["e"], max_bytes=MAX_REPLY_BYTES)
    except dot_reply.ReplyTooLong:
        return _unreadable(ticket, "too_long", f"{name}'s reply was too long to be a monthly update.")
    except dot_reply.RequestMissing:
        return _unreadable(ticket, "request_missing", f"MLAI couldn't find its request in your chat with {name}.")
    try:
        block = draft_block(reply.text, ticket["k"])
    except Unreadable as problem:
        return _unreadable(ticket, problem.code, problem.reason)
    if block is None:
        if reply.blocked:
            reason = NEEDS_YOU.get(reply.blocked, "{name} stopped and is waiting for you in ChatGPT.").format(name=name)
            return _state("needs_you", reply.blocked, reason)
        return _state("waiting")
    try:
        arguments = arguments_for(parse(block), company_id=company.pk, month=ticket["m"], request_id=request_id,
            update_id=ticket.get("up"), expected_revision=ticket.get("x"))
        month, request_id = validate_save(arguments)
        with transaction.atomic():
            from django.contrib.auth import get_user_model
            from .oauth import company_for
            get_user_model().objects.select_for_update().get(pk=user.pk)
            company = company_for(user, company.pk)
            result = save_agent_draft(company, user, arguments, month=month, request_id=request_id,
                client=installation.name or "ChatGPT Dot", via=VIA, replay_any=True)
    except Unreadable as problem:
        return _unreadable(ticket, problem.code, problem.reason)
    except RevisionConflict:
        return _unreadable(ticket, "edited_since", f"You changed this update while {name} was drafting, so MLAI kept your version.")
    except ValidationError as exc:
        detail = exc.detail[0] if isinstance(exc.detail, list) and exc.detail else exc.detail
        return _unreadable(ticket, "invalid", str(detail))
    _audit("pulse_chat_reply_saved", user_id=user.pk, company_id=str(company.pk), request_id=request_id,
        update_id=result["updateId"], revision_id=result["revisionId"], replayed=result.get("replayed", False))
    return {"state": "saved", "updateId": result["updateId"], "revisionId": result["revisionId"],
        "via": VIA if not result.get("replayed") else "mcp", "reason": None, "code": None}


def _unreadable(ticket, code, reason):
    _audit("pulse_chat_reply_unreadable", user_id=ticket["u"], company_id=ticket["c"], request_id=ticket["r"], code=code)
    return _state("unreadable", code, reason)
