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

The reply is read by the open Pulse page (``status``) and by the scheduler when
no page is open (``startup_updates/agent_requests.py``); both use ``follow``.
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import date
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL
import json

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
# As long as the longest wait: a Muse or Claude Duet inbox keeps a message for a day.
TICKET_MAX_AGE = 24 * 60 * 60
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
    value = value.strip().lstrip(DRESSING).rstrip(DRESSING.replace(">", "")).strip()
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


# The owner's private room ----------------------------------------------------------

def owner_room(user, installation_id, channel_id, public_key, *, app_id=DOT_APP, binding_revision=None):
    """Require the same owner, verified device and current private binding as the DM screen."""
    from agent_runtime import native_providers, native_sources
    from agent_runtime.models import AgentInstallation
    from agent_runtime.native_views import native_crypto_public_key
    native_sources.require_native()
    try:
        installation_id = UUID(str(installation_id))
    except (TypeError, ValueError, AttributeError):
        raise NotFound("This agent is unavailable.") from None
    if not isinstance(app_id, str) or app_id not in native_providers.PERSONAL_APP_IDS:
        raise NotFound("This agent is unavailable.")
    if app_id in getattr(settings, "PULSE_AGENT_APPS_DISABLED", ()):
        raise NotFound("Drafting is paused for this agent.")
    installation = AgentInstallation.objects.filter(pk=installation_id, owner=user, app_id=app_id).first()
    if installation is None:
        raise NotFound("This agent is unavailable.")
    if not isinstance(public_key, str) or not native_crypto_public_key(public_key):
        raise PermissionDenied("Use a verified MLAI Chat device.")
    native_sources.current_device(user, public_key=public_key)
    return installation, _current_room(installation, channel_id, app_id, binding_revision)


def recorded_room(row):
    """The room of a request its owner already sent, for reading the answer with no device present."""
    from agent_runtime import native_sources
    native_sources.require_native()
    installation = row.installation
    if installation is None or installation.owner_id != row.user_id or installation.app_id != row.app_id:
        raise NotFound("This agent is unavailable.")
    if row.app_id in getattr(settings, "PULSE_AGENT_APPS_DISABLED", ()):
        raise NotFound("Drafting is paused for this agent.")
    return installation, _current_room(installation, row.channel_id, row.app_id, row.binding_revision)


def _current_room(installation, channel_id, app_id, binding_revision):
    """The owner's verified private room, only while it is the connection the request was made for."""
    from agent_runtime import bridge_signin, dot_matrix, grok_routine_link, native_providers, private_inbox_link
    if app_id != DOT_APP and not native_providers.private_dm_available(app_id, installation.owner_id, installation.community_id):
        raise NotFound("This agent is unavailable.")
    if app_id != DOT_APP and private_inbox_link.serves(installation):
        binding = private_inbox_link.binding(installation, channel_id)
        if not private_inbox_link.draft_revision(installation):
            raise PermissionDenied("Finish pairing this agent in Apps & agents before asking for a draft.")
    elif app_id == "grok-bot" and grok_routine_link.serves(installation):
        binding = grok_routine_link.binding(installation, channel_id)
    else:
        if app_id == "claude-duet":
            raise NotFound("This agent requires a private inbox.")
        binding = dot_matrix.available_room(installation, channel_id)
        bridge_signin.require_connected(installation)
    if app_id != DOT_APP or binding_revision is not None:
        if binding_revision != _recipient_revision(binding):
            raise dot_matrix.BindingChanged()
    return binding


def _recipient_revision(binding):
    from agent_runtime import private_inbox_link
    if isinstance(binding, private_inbox_link.Binding):
        return private_inbox_link.recipient_revision(binding.installation)
    return binding.fingerprint()


def _transport(binding):
    """Use only the transport that verified this owner's room."""
    from agent_runtime import dot_matrix, grok_routine_link, private_inbox_link
    if isinstance(binding, private_inbox_link.Binding):
        from agent_runtime import private_inbox_transport
        return private_inbox_transport
    if isinstance(binding, grok_routine_link.Binding):
        from agent_runtime import grok_routine_transport
        return grok_routine_transport
    if isinstance(binding, dot_matrix.Binding):
        return dot_matrix
    raise PermissionDenied("Unsupported agent connection.")


def _audit(event_type, **metadata):
    from agent_runtime import runtime
    try:
        runtime.audit(event_type, **metadata)
    except Exception:  # The audit row is a record; it must never lose the founder's draft.
        logger.exception("pulse_chat_reply_audit_failed event=%s", event_type)


# Send ----------------------------------------------------------------------------

def review_inputs(data, user, company, update):
    """Scope the handoff to the inputs the founder reviewed for this revision."""
    from startup_updates.models import StartupManualDocument
    from startup_updates.revisions import RevisionConflict
    if "review" in data and (not data.get("appId") or not data.get("bindingRevision")):
        raise ValidationError("Select a connected agent before sending.")
    if "review" not in data:
        if "appId" in data or "bindingRevision" in data:
            raise ValidationError("Review the request before sending.")
        return None
    if ("expectedRevision" not in data or isinstance(data["expectedRevision"], bool)
            or data["expectedRevision"] != (update.current_revision_id if update else None)):
        raise RevisionConflict("The saved update changed. Open it and review your request again.")
    value = data["review"]
    if not isinstance(value, dict) or set(value) != {"notes", "documents", "sources", "nonce"}:
        raise ValidationError("Review the selected inputs.")
    notes, documents, sources = value["notes"], value["documents"], value["sources"]
    if (not isinstance(notes, str) or len(notes) > 4000 or not isinstance(documents, list)
            or len(documents) > 20 or not isinstance(sources, dict) or len(sources) > 32
            or any(not re.fullmatch("[a-z0-9_-]{1,64}", key) or
                   (pin is not None and type(pin) is not int) for key, pin in sources.items())):
        raise ValidationError("Invalid request inputs.")
    try:
        nonce = str(UUID(str(value["nonce"])))
        ids = [UUID(str(item)) for item in documents]
    except ValueError:
        raise ValidationError("Invalid request or document.") from None
    files = []
    if ids:
        rows = StartupManualDocument.objects.filter(pk__in=ids, company=company, created_by=user,
            organization=company.organization, extraction_status="processed").exclude(extracted_text="").order_by("pk")
        files = [{"file": doc.original_filename, "text": doc.extracted_text} for doc in rows]
        if len(files) != len(ids):
            raise ValidationError("A selected file is unavailable. Review the files again.")
    # Tool pins bind the receipt. No connector credentials, records or tool
    # permissions are passed to a personal conversation.
    return {"notes": notes, "files": files, "sources": sources, "nonce": nonce}


def requested_scope(data):
    """What the founder let the agent use. Clients that predate the choice share the brief only."""
    scope = data.get("toolScope", draft_task.BRIEF_ONLY)
    if scope not in draft_task.SCOPES:
        raise ValidationError("Choose what your agent can use.")
    return scope


def send(*, user, company, installation_id, channel_id, public_key, month, zone, reporting_zone, now, update=None,
        review=None, app_id=DOT_APP, binding_revision=None, scope=draft_task.BRIEF_ONLY):
    """Send the request to the chosen private DM and issue an owner-bound status ticket."""
    from startup_updates import agent_requests
    from startup_updates.models import StartupProfile
    if (review is not None and not binding_revision) or (review is None and (app_id != DOT_APP or binding_revision)):
        raise PermissionDenied("Review this request before sharing it with your agent.")
    installation, binding = owner_room(user, installation_id, channel_id, public_key,
        app_id=app_id, binding_revision=binding_revision)
    if review is None:
        scope = draft_task.OWN_APPS  # The older request always let the agent search its own apps.
    profile = StartupProfile.objects.filter(organization=company.organization).first()
    expected = update.current_revision_id if update is not None else None
    request_id = str(uuid4())
    if review is not None:
        context = [user.pk, str(company.pk), str(installation.pk), app_id, binding_revision, month,
                   update.pk if update else None, expected, review, scope]
        request_id = str(uuid5(NAMESPACE_URL, json.dumps(context, sort_keys=True)))
    task = draft_task.build_chat_task(company=company, profile=profile, month=month, zone=zone, now=now,
        reporting_zone=reporting_zone, update=update, expected_revision=expected, request_id=request_id,
        review=review, scope=scope)
    transaction_id = hashlib.sha256(("pulse-chat-reply:" + request_id).encode()).hexdigest()[:48]
    # These connectors tell the agent to only chat. The mark is the owner's go-ahead to read their apps for this request.
    marked = {"owner_request": "monthly_update"} if scope == draft_task.OWN_APPS and app_id != DOT_APP else {}
    receipt = _transport(binding).send_text(binding, task["prompt"], transaction_id, **marked)
    row = agent_requests.record(request_id=request_id, user=user, company=company, installation=installation, app_id=app_id,
        channel_id=channel_id, binding_revision=_recipient_revision(binding), event_id=receipt["event_id"],
        scope=scope, month=date.fromisoformat(task["month"] + "-01"),
        update_id=update.pk if update is not None else None, revision_id=expected)
    _audit("pulse_chat_reply_requested", user_id=user.pk, company_id=str(company.pk), installation_id=str(installation.pk),
        request_id=request_id, event_id=receipt["event_id"], month=task["month"], update_id=update.pk if update is not None else None, app_id=app_id, scope=scope)
    return {"prompt": task["prompt"], "month": task["month"], "windowStart": task["windowStart"], "windowEnd": task["windowEnd"],
        "requestId": request_id, "serviceName": task["serviceName"], "agentName": installation.name,
        "toolScope": scope, "ticket": signed(ticket_for(row))}


# Status --------------------------------------------------------------------------

def ticket_for(row):
    """What a check needs to know about one request, from its stored row."""
    return {"u": row.user_id, "c": str(row.company_id), "i": str(row.installation_id), "ch": row.channel_id,
        "r": str(row.pk), "e": row.event_id, "m": row.month.isoformat()[:7], "up": row.base_update_id,
        "x": row.base_revision_id, "k": draft_task.reply_code(str(row.pk)), "app": row.app_id,
        "binding": row.binding_revision, "reviewed": True, "s": row.scope}


def signed(ticket):
    return signing.dumps(ticket, salt=TICKET_SALT, compress=True)


def current_request(*, user, company, month):
    """The founder's latest request for a month, so a reloaded page picks up where it was."""
    from startup_updates import agent_requests
    row = agent_requests.latest(user=user, company=company, month=month)
    if row is None:
        return None
    return {"requestId": str(row.pk), "month": row.month.isoformat()[:7], "agentName": row.agent_name, "appId": row.app_id,
        "installationId": str(row.installation_id) if row.installation_id else None, "toolScope": row.scope,
        "requestedAt": row.created_at.isoformat(), "state": row.state, "code": row.code or None, "reason": row.reason or None,
        "updateId": row.saved_update_id, "baseUpdateId": row.base_update_id,
        "ticket": signed(ticket_for(row)) if row.state in row.OPEN_STATES else None}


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


def outcome(state, code=None, reason=None):
    return {"state": state, "code": code, "reason": reason, "updateId": None, "revisionId": None, "via": None}


NEEDS_YOU = {
    "approval": "{name} asked you something in {provider}.",
    "handoff": "{name} wants you to continue in {provider}.",
}


def _thin(arguments):
    """No achievements and nothing from an app: the agent did not get to search."""
    return not arguments["narrative"].get("highlights") and all(
        source["provider"].casefold() in {"founder", "manual"} for source in arguments.get("sources", []))


def status(*, user, company, ticket, public_key):
    """Where the request stands, for the founder's open Pulse page."""
    return follow(user=user, company=company, ticket=ticket, room=lambda: owner_room(user, ticket["i"], ticket["ch"], public_key,
        app_id=ticket.get("app", DOT_APP), binding_revision=ticket.get("binding")))


def follow(*, user, company, ticket, room):
    """Read the agent's answer and save it once it is complete. ``room`` verifies and returns the private room."""
    from startup_updates import agent_requests
    result = _follow(user=user, company=company, ticket=ticket, room=room)
    agent_requests.note(ticket["r"], result)
    return result


def _follow(*, user, company, ticket, room):
    from agent_runtime import dot_reply
    from startup_updates.revisions import RevisionConflict
    month = date.fromisoformat(ticket["m"] + "-01")
    request_id = ticket["r"]
    own_apps = ticket.get("s") == draft_task.OWN_APPS
    # An own-apps draft may have been saved beside an update the founder kept editing.
    existing = find_request(company, month, request_id, None if own_apps else ticket.get("up"))
    if existing is not None:
        via = ((existing.current_revision.structured_memo.get("_agent_provenance") or {}).get("via")
            if existing.current_revision_id else None) or "mcp"
        return _saved(existing, via if via == VIA else "mcp")
    from agent_runtime import dot_matrix, native_providers
    app_id = ticket.get("app", DOT_APP)
    installation, binding = room()
    provider = "ChatGPT" if app_id == DOT_APP else native_providers.PRIVATE_AGENTS[app_id].name
    name = installation.name or provider
    transport = _transport(binding)
    try:
        if transport is dot_matrix:
            reply = dot_reply.read_after(binding, ticket["e"], max_bytes=MAX_REPLY_BYTES)
        else:
            text = transport.read_reply(binding, ticket["e"])
            if text is None:
                return outcome("waiting")
            reply = dot_reply.Reply(text, None)
    except dot_reply.ReplyTooLong:
        return _unreadable(ticket, "too_long", f"{name}'s reply was too long to be a monthly update.")
    except dot_reply.RequestMissing:
        return _unreadable(ticket, "request_missing", f"MLAI couldn't find its request in your chat with {name}.")
    try:
        block = draft_block(reply.text, ticket["k"])
    except Unreadable as problem:
        return _unreadable(ticket, problem.code, problem.reason)
    if block is None:
        if transport is not dot_matrix:
            # These transports accept only one answer. A partial marker cannot arrive later.
            return _unreadable(ticket, "missing_markers", f"{name} replied without a complete draft. Check your private chat.")
        if reply.blocked:
            reason = NEEDS_YOU.get(reply.blocked, "{name} stopped and is waiting for you in {provider}.").format(name=name, provider=provider)
            return outcome("needs_you", reply.blocked, reason)
        return outcome("waiting")
    separate = None
    try:
        arguments = arguments_for(parse(block), company_id=company.pk, month=ticket["m"], request_id=request_id,
            update_id=ticket.get("up"), expected_revision=ticket.get("x"))
        if own_apps and _thin(arguments):
            raise Unreadable("thin", f"{name} didn't bring back anything from its apps, so MLAI didn't save it. "
                f"Check the apps connected in {provider}, then ask again.")
        if ticket.get("reviewed") and not own_apps and any(row["provider"].casefold() not in {"founder", "manual"}
                                                           for row in arguments.get("sources", [])):
            raise Unreadable("scope", "This agent cited material outside the reviewed brief.")
        try:
            result = _save(user, company, arguments, client=installation.name or provider)
        except RevisionConflict:
            if not own_apps:
                raise
            # Keep the founder's edits where they are and the agent's work beside them.
            beside = {key: value for key, value in arguments.items() if key not in {"updateId", "expectedRevision"}}
            result = _save(user, company, beside, client=installation.name or provider)
            separate = f"You changed this update while {name} was drafting, so MLAI kept yours and saved this as a separate private draft."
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
        "via": VIA if not result.get("replayed") else "mcp", "reason": separate, "code": "separate" if separate else None}


def _save(user, company, arguments, *, client):
    from django.contrib.auth import get_user_model
    from .oauth import company_for
    month, request_id = validate_save(arguments)
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=user.pk)
        company = company_for(user, company.pk)
        return save_agent_draft(company, user, arguments, month=month, request_id=request_id, client=client, via=VIA,
            replay_any=True)


def _unreadable(ticket, code, reason):
    _audit("pulse_chat_reply_unreadable", user_id=ticket["u"], company_id=ticket["c"], request_id=ticket["r"], code=code)
    return outcome("unreadable", code, reason)
