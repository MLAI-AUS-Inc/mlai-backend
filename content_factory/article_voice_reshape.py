"""Let a founder's own agent reshape the tone of an article Content Factory writes.

Content Factory asks while the article is still being written, after its own
review passed and before images, build and preview. This module decides
whether the request applies and keeps one row per request
(``ArticleVoiceReshape``). The scheduler stage in
``article_voice_reshape_worker`` sends the paragraphs to the founder's ChatGPT
Dot and reads the reply. Content Factory checks every returned paragraph and
keeps Roo's wording wherever a check fails, so nothing here ever changes an
article.

Sending in the founder's name without their device present needs standing
consent, recorded once per founder and startup as an agent audit event
(``CHOICE_EVENT``) together with the agent they chose. The owner approved this
on 11 Dec 2026. Everything is off unless ``ARTICLES_VOICE_RESHAPE_ENABLED`` is
true and the startup is listed in ``ARTICLES_VOICE_RESHAPE_ORGANIZATION_IDS``.
"""

import hashlib
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

CHOICE_EVENT = "article_voice.choice"
CONSENT_VERSION = "article-voice-reshape-v1"
CONSENT_TEXT = ("MLAI will send this startup's article paragraphs to {agent} in your name, ask it to rewrite "
                "their tone, and check every paragraph before using it. You review the article before it is published.")
WORKFLOWS = frozenset({"direct_generate", "confirmed_topic"})
REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
PARAGRAPH_KEY = re.compile(r"^[A-Za-z0-9_.:\[\]-]{1,160}$")
MAX_PARAGRAPHS = 80
MAX_PARAGRAPH_CHARS = 2400
MAX_TOTAL_BYTES = 60_000
MAX_BRIEF_CHARS = 1500
PART_BYTES = 3000
# Content Factory waits about five minutes. The backend counts a run with no
# progress for ten minutes as stalled, so the agent gets a little less than
# five and Content Factory always sees a final state before it stops waiting.
DEFAULT_WAIT_SECONDS = 270


class Refused(Exception):
    def __init__(self, reason, status=400):
        super().__init__(reason)
        self.reason, self.status = reason, status


def enabled():
    return bool(getattr(settings, "ARTICLES_VOICE_RESHAPE_ENABLED", False))


def organization_allowed(organization_id):
    """True for a listed organization id, or for every organization when "*" is listed."""
    allowed = {str(item).strip() for item in getattr(settings, "ARTICLES_VOICE_RESHAPE_ORGANIZATION_IDS", []) or []}
    return organization_id is not None and ("*" in allowed or str(organization_id) in allowed)


def available_for(organization):
    return enabled() and organization_allowed(getattr(organization, "pk", None))


def wait_seconds():
    return DEFAULT_WAIT_SECONDS


def service_key_matches(presented):
    expected = getattr(settings, "CONTENT_FACTORY_VOICE_RESHAPE_KEY", "") or ""
    return (len(expected) >= 24 and isinstance(presented, str)
            and secrets.compare_digest(presented.encode(), expected.encode()))


# The founder's choice -------------------------------------------------------

def owned_agents(user):
    """The founder's own Dots, with whether each can be reached right now."""
    from agent_runtime import bridge_signin
    from agent_runtime.models import AgentInstallation
    agents = []
    rows = AgentInstallation.objects.filter(owner_id=getattr(user, "pk", None), app_id="openai-dot",
                                            is_active=True, state="active").order_by("created_at")[:10]
    for installation in rows:
        try:
            connected = bridge_signin.connection(installation) == "connected"
        except Exception:
            connected = False
        agents.append({"id": str(installation.pk), "name": installation.name, "connected": connected})
    return agents


def current_choice(user_id, organization_id):
    """The latest recorded choice for this founder and startup, or None."""
    from agent_runtime.models import AgentAuditEvent
    row = (AgentAuditEvent.objects.filter(event_type=CHOICE_EVENT, metadata__user_id=str(user_id),
                                          metadata__organization_id=str(organization_id))
           .order_by("-pk").first())
    if row is None:
        return None
    meta = row.metadata if isinstance(row.metadata, dict) else {}
    agent = meta.get("installation_id")
    consented = meta.get("consent_version") == CONSENT_VERSION and agent is not None
    return {"installation_id": agent if consented else None, "consent_version": meta.get("consent_version"),
            "chosen_at": row.created_at}


def save_choice(*, user, organization, installation_id, consent):
    """Record "Use <agent>" with consent, or "Use Roo" (installation_id None)."""
    from agent_runtime import runtime
    from agent_runtime.models import AgentInstallation
    metadata = {"user_id": str(user.pk), "organization_id": str(organization.pk), "installation_id": None,
                "consent_version": None}
    if installation_id is not None:
        if consent is not True:
            raise Refused("consent_required")
        installation = AgentInstallation.objects.filter(
            pk=installation_id, owner_id=user.pk, app_id="openai-dot", is_active=True, state="active").first()
        if installation is None:
            raise Refused("agent_unavailable", 404)
        metadata.update(installation_id=str(installation.pk), consent_version=CONSENT_VERSION,
                        consent_text=CONSENT_TEXT.format(agent=installation.name))
    runtime.audit(CHOICE_EVENT, **metadata)
    return current_choice(user.pk, organization.pk)


# Deciding a request ---------------------------------------------------------

def requester_id(run):
    for source in (run.run_request, run.job_meta):
        value = source.get("roo_points_requested_by_user_id") if isinstance(source, dict) else None
        if value is not None and str(value).isdigit():
            return int(value)
    return None


def decide(run):
    """(installation, user) when every condition holds, else Refused(reason).

    Each condition is one that a review of the plan found missing: the switch
    and allowlist, an ordinary article run that is still running, the founder
    who asked for this article, their own choice and consent for this startup,
    an agent they own that is active, granted and signed in, membership of the
    startup, and no other request already using that agent.
    """
    from agent_runtime import bridge_signin
    from agent_runtime.models import AgentGrant, AgentInstallation
    from django.contrib.auth import get_user_model
    from founder_tools.services import user_may_use_organization
    from .models import ArticleVoiceReshape
    if not enabled():
        raise Refused("switched_off")
    organization = run.organization
    if organization is None or not organization_allowed(organization.pk):
        raise Refused("not_allowlisted")
    if run.workflow not in WORKFLOWS:
        raise Refused("not_an_article")
    if run.status != "running":
        raise Refused("run_not_running")
    user_id = requester_id(run)
    user = get_user_model().objects.filter(pk=user_id, is_active=True).first() if user_id else None
    if user is None:
        raise Refused("no_requester")
    choice = current_choice(user.pk, organization.pk)
    if choice is None or choice["installation_id"] is None:
        raise Refused("roo_chosen")
    installation = AgentInstallation.objects.filter(
        pk=choice["installation_id"], owner_id=user.pk, app_id="openai-dot", is_active=True, state="active").first()
    now = timezone.now()
    if installation is None or not AgentGrant.objects.filter(
            installation=installation, revoked_at__isnull=True, expires_at__gt=now).exists():
        raise Refused("agent_unavailable")
    if bridge_signin.connection(installation) != "connected":
        raise Refused("agent_signed_out")
    if not user_may_use_organization(user, organization):
        raise Refused("not_a_member")
    if ArticleVoiceReshape.objects.filter(installation=installation,
                                          state__in=ArticleVoiceReshape.ACTIVE_STATES).exists():
        raise Refused("agent_busy")
    return installation, user


# Requests from Content Factory -----------------------------------------------

def _clean_paragraphs(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_PARAGRAPHS:
        raise Refused("invalid_paragraphs")
    cleaned, seen, total = [], set(), 0
    for item in raw:
        key = item.get("key") if isinstance(item, dict) else None
        text = item.get("text") if isinstance(item, dict) else None
        if (not isinstance(key, str) or not PARAGRAPH_KEY.fullmatch(key) or key in seen
                or not isinstance(text, str) or not text.strip() or len(text) > MAX_PARAGRAPH_CHARS
                or "\x00" in text or "[[" in text or "]]" in text):
            raise Refused("invalid_paragraphs")
        seen.add(key)
        total += len(text.encode())
        cleaned.append({"key": key, "text": " ".join(text.split())})
    if total > MAX_TOTAL_BYTES:
        raise Refused("too_long")
    return cleaned


def build_parts(code, paragraphs, brief):
    """Split numbered paragraphs into messages of about PART_BYTES each."""
    groups, current, size = [], [], 0
    for number, paragraph in enumerate(paragraphs, 1):
        length = len(paragraph["text"].encode()) + 12
        if current and size + length > PART_BYTES:
            groups.append(current)
            current, size = [], 0
        current.append({"n": number, "key": paragraph["key"], "text": paragraph["text"]})
        size += length
    if current:
        groups.append(current)
    parts = []
    for index, group in enumerate(groups, 1):
        marker = f"{code}-{index}"
        parts.append({"marker": marker, "numbers": [item["n"] for item in group],
                      "keys": {str(item["n"]): item["key"] for item in group},
                      "text": part_message(marker, index, len(groups), group, brief)})
    return parts


def part_message(marker, index, count, group, brief):
    voice = f"\nHow I want articles to sound: {brief}\n" if brief else ""
    body = "\n\n".join(f"[[{item['n']}]] {item['text']}" for item in group)
    return (
        f"MLAI article voice request {marker} (part {index} of {count})\n\n"
        "Please rewrite each paragraph below in my own voice and tone, as I would write it.\n"
        "Rules:\n"
        "1. Change wording and tone only. Keep every fact, number, name, quote and placeholder such as {{L1}} exactly.\n"
        "2. Add nothing new and leave out nothing that matters. Do not use tools or look anything up.\n"
        "3. Do not use dashes, bullet points, headings or formatting.\n"
        "4. Reply with each paragraph after its marker, in the same order, and nothing else.\n"
        f"5. End your reply with the line [[END {marker}]]\n"
        f"{voice}\n{body}\n"
    )


def create_request(run_id, data):
    """Create, or return, the request Content Factory names by its request id."""
    from workflow_runs.models import ContentFactoryRun
    from .models import ArticleVoiceReshape
    request_id = data.get("request_id") if isinstance(data, dict) else None
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        raise Refused("invalid_request_id")
    existing = ArticleVoiceReshape.objects.filter(request_id=request_id).first()
    if existing is not None:
        if existing.run_id != run_id:
            raise Refused("request_id_reused", 409)
        return existing
    run = ContentFactoryRun.objects.select_related("organization").filter(run_id=run_id).first()
    if run is None:
        raise Refused("unknown_run", 404)
    paragraphs = _clean_paragraphs(data.get("paragraphs"))
    brief = data.get("voice_brief") or ""
    if not isinstance(brief, str) or len(brief) > MAX_BRIEF_CHARS:
        raise Refused("invalid_voice_brief")
    brief = " ".join(brief.split())
    now = timezone.now()
    row = ArticleVoiceReshape(request_id=request_id, run_id=run_id, organization=run.organization,
                              deadline_at=now + timedelta(seconds=wait_seconds()))
    try:
        installation, user = decide(run)
    except Refused as refused:
        row.state, row.reason = "declined", refused.reason
        row.user_id = requester_id(run)
        if row.user_id is not None:
            from django.contrib.auth import get_user_model
            row.user_id = get_user_model().objects.filter(pk=row.user_id).values_list("pk", flat=True).first()
    else:
        row.installation, row.user, row.agent_name, row.state = installation, user, installation.name, "queued"
        code = hashlib.sha256(request_id.encode()).hexdigest()[:8].upper()
        row.parts = build_parts(code, paragraphs, brief)
    return _insert(row)


def _insert(reshape_request):
    """Insert one request; a lost race for the same agent becomes "agent_busy"."""
    from .models import ArticleVoiceReshape
    try:
        with transaction.atomic():
            reshape_request.save(force_insert=True)
    except IntegrityError:
        existing = ArticleVoiceReshape.objects.filter(request_id=reshape_request.request_id).first()
        if existing is not None:
            if existing.run_id != reshape_request.run_id:
                raise Refused("request_id_reused", 409)
            return existing
        reshape_request.state, reshape_request.reason = "declined", "agent_busy"
        reshape_request.installation, reshape_request.parts = None, []
        reshape_request.save(force_insert=True)
    return reshape_request


def touch_run(row):
    """Content Factory is waiting on the agent: keep the run from looking stalled."""
    from workflow_runs.models import ContentFactoryRun
    if row.state in row.ACTIVE_STATES:
        ContentFactoryRun.objects.filter(run_id=row.run_id, status="running").update(updated_at=timezone.now())


def finish_if_overdue(row):
    from .models import ArticleVoiceReshape
    if row.state in row.ACTIVE_STATES and timezone.now() >= row.deadline_at:
        ArticleVoiceReshape.objects.filter(pk=row.pk, state=row.state).update(
            state="timed_out", reason="no_reply_in_time", lease_token=None, updated_at=timezone.now())
        row.refresh_from_db()
    return row


def status_payload(row):
    payload = {"request_id": row.request_id, "state": row.state, "reason": row.reason,
               "agent_name": row.agent_name, "final": row.state not in row.ACTIVE_STATES}
    if row.state in ("answered", "timed_out"):
        payload["paragraphs"] = [{"key": key, "text": text} for key, text in (row.replies or {}).items()]
    return payload


OUTCOME_PHASES = ("assembly", "final")


def record_outcome(row, data):
    from .models import ArticleVoiceReshape
    phase = data.get("phase") if isinstance(data, dict) else None
    if phase not in OUTCOME_PHASES:
        raise Refused("invalid_phase")
    adopted = data.get("adopted")
    sent, kept = data.get("sent"), data.get("kept")
    paragraphs = data.get("paragraphs") or []
    if (type(adopted) is not bool or type(sent) is not int or type(kept) is not int
            or not 0 <= kept <= sent <= MAX_PARAGRAPHS or not isinstance(paragraphs, list)
            or len(paragraphs) > MAX_PARAGRAPHS):
        raise Refused("invalid_outcome")
    cleaned = []
    for item in paragraphs:
        if not isinstance(item, dict):
            raise Refused("invalid_outcome")
        path, roo, agent = item.get("path"), item.get("roo_text"), item.get("agent_text")
        if (not isinstance(path, str) or not PARAGRAPH_KEY.fullmatch(path) or not isinstance(roo, str)
                or not isinstance(agent, str) or len(roo) > MAX_PARAGRAPH_CHARS or len(agent) > MAX_PARAGRAPH_CHARS):
            raise Refused("invalid_outcome")
        cleaned.append({"path": path, "roo_text": roo, "agent_text": agent})
    reason = data.get("reason") or ""
    if not isinstance(reason, str) or len(reason) > 64:
        raise Refused("invalid_outcome")
    outcome = dict(row.outcome or {})
    outcome[phase] = {"adopted": adopted, "sent": sent, "kept": kept, "reason": reason, "paragraphs": cleaned,
                      "recorded_at": timezone.now().isoformat()}
    ArticleVoiceReshape.objects.filter(pk=row.pk).update(outcome=outcome, updated_at=timezone.now())
    row.outcome = outcome
    return row


# What the apps show ----------------------------------------------------------

def run_summary(row):
    """The founder-facing state of one request, for the article card and review."""
    outcome = row.outcome or {}
    final = outcome.get("final") or outcome.get("assembly") or {}
    if row.state in row.ACTIVE_STATES:
        state = "reshaping"
    elif final.get("adopted"):
        state = "reshaped"
    elif row.state == "declined":
        state = "not_used"
    else:
        state = "kept_roo"
    summary = {"state": state, "agentName": row.agent_name}
    if final:
        summary.update(kept=final.get("kept", 0), sent=final.get("sent", 0))
        if final.get("adopted"):
            summary["paragraphs"] = [{"path": item["path"], "rooText": item["roo_text"], "agentText": item["agent_text"]}
                                     for item in final.get("paragraphs", [])]
    return summary


def founder_payload(*, user, organization):
    from .models import ArticleVoiceReshape
    available = available_for(organization)
    payload = {"available": available, "consentVersion": CONSENT_VERSION, "agents": [], "choice": None, "runs": {}}
    if not available:
        return payload
    agents = owned_agents(user)
    choice = current_choice(user.pk, organization.pk)
    chosen = choice["installation_id"] if choice else None
    payload["agents"] = [{**agent, "consentText": CONSENT_TEXT.format(agent=agent["name"])} for agent in agents]
    payload["choice"] = {"agentId": chosen if any(agent["id"] == chosen for agent in agents) else None}
    rows = ArticleVoiceReshape.objects.filter(organization=organization).exclude(state="declined").order_by("-created_at")[:20]
    for row in rows:
        payload["runs"].setdefault(row.run_id, run_summary(row))
    return payload
