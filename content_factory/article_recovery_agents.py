"""Reviewed Articles advice in an existing owner's DM. No setup or publication authority.

The caller authenticates the explicit startup, derives a current eligible case,
and revalidates it on send. Assignment receipts live outside all website, team,
billing and setup projections. No provider ever receives an action token.
"""
from __future__ import annotations

import base64
import json
import re
import secrets
from datetime import timedelta
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException, NotFound, ValidationError

from agent_runtime.models import AgentEvent
from agent_runtime.policy import AgentPermissionDenied, canonical_hash
from founder_tools.services import user_may_use_organization

from . import article_recovery_agents_routes as routes
from . import article_recovery_metrics as metrics


SOURCE = "articles-private-help"
EVENT = "articles.advice.v1"
TOKEN_TTL = 600
MAX_ATTEMPTS = 2
ISSUES = {
    "public_start": "The copy of my website could not start with the available public settings. "
                    "Which startup setting should my developer check first?",
    "public_build": "Building the public pages stopped before the website could open. "
                    "How can my developer check for a supported build that needs no private credentials?",
    "public_data": "The preview could not load public content needed by the website. "
                   "How can my developer confirm whether an approved public data export is available?",
    "hosting_rules": "The preview could not confirm which pages the host serves. "
                     "What public routing or build information should I ask my developer to verify?",
    "public_route": "The preview could not open an expected public page. "
                    "How can my developer check the page address, direct navigation and reloads?",
}


class Changed(APIException):
    status_code = 409
    default_detail = "Refresh this issue and review the private request again."


def brief(category):
    """Return only the non-identifying, pre-approved steps request for this diagnosis."""
    # Deliberately no interpolation of site text, URLs, model output, errors,
    # filenames, draft data, user or installation names. Copy uses the same text.
    issue = ISSUES.get(category) if isinstance(category, str) else None
    if not issue:
        raise NotFound()
    return ("Please help me get my public website ready for an MLAI article preview. " + issue
            + " Give me a short checklist and explain how to confirm it works for a signed-out visitor. "
              "Reply with advice only. Please do not use other tools, access files, make changes, "
              "contact external services or ask for private keys.")


def _authorize(user, case):
    site = case["site"]
    if (not user.is_active or not user.pk or site.authorized_by_id != user.pk or site.state != "connected"
            or not user_may_use_organization(user, site.organization)
            or not all(re.fullmatch("[a-f0-9]{64}", str(case.get(k))) for k in ("id", "revision"))):
        raise NotFound()
    return site


def _resource(site_id):
    # Agent runtime's validate_resource rejects leading underscores. No grant,
    # subscription, webhook or generic event ingestion can select this stream.
    return "_articles-help:" + canonical_hash(str(site_id))


def purge(site_id):
    """After website erasure invalidates its cases, remove only private recovery receipts."""
    return AgentEvent.objects.filter(resource=_resource(site_id), source=SOURCE, event_type=EVENT).delete()[0]


def _key(user, case):
    # Keep the unique key stable even across Django signing key rotation.
    site = case["site"]
    return {"source": SOURCE, "source_event_id": canonical_hash(
        [str(user.pk), str(case["companyId"]), str(site.pk), case["id"]])}


def _cipher(purpose):
    key = salted_hmac("article-recovery.v1." + purpose, "private", algorithm="sha256").digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _scope(user, case):
    site = case["site"]
    return canonical_hash([_key(user, case), case["revision"], case["category"], case["sourceSha"],
        case.get("optional"), site.generation, site.configuration_version, str(site.organization_id),
        site.branch, site.app_root, site.github_repo, str(site.repository_id), str(site.installation_id)])


def _assignment(user, case, device, route, text):
    return canonical_hash([EVENT, _scope(user, case), device, route.revision, route.label, routes.MODE, text])


def _token(user, case, device, route, text, retry):
    data = [route.installation_id, _assignment(user, case, device, route, text), retry]
    return _cipher("action").encrypt(json.dumps(data).encode()).decode("ascii")


def _open(token):
    try:
        if not isinstance(token, str) or len(token) > 512 or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", token):
            raise Changed()
        if base64.urlsafe_b64encode(base64.urlsafe_b64decode(token)).decode("ascii") != token:
            raise Changed()
        data = _cipher("action").decrypt(token.encode(), ttl=TOKEN_TTL)
        installation, digest, retry = json.loads(data)
        if str(UUID(installation)) != installation:
            raise Changed()
        return installation, digest, retry
    except (InvalidToken, TypeError, ValueError, AttributeError):
        raise Changed() from None


def _get(user, case):
    return AgentEvent.objects.filter(**_key(user, case), resource=_resource(case["site"].pk),
                                     event_type=EVENT).first()


def _receipt(row, route, text, *, refresh=False):
    """Read-only projection. A reply has no authority over a website or draft."""
    if not row:
        return None
    data = row.payload
    state = data["state"]
    age = timezone.now() - row.occurred_at
    expired = age >= timedelta(seconds=data["ttl"])
    if route and state != "rejected":
        try:
            if not route.direct:
                # Includes a correlated reply that beat a Grok timeout or a
                # process death between the inbox write and our own receipt.
                observed = routes.local_delivery(route, data["tx"], text)
                if observed == "replied" or state in {"preparing", "unknown"} and observed:
                    state = observed
            elif refresh and state == "sent" and not expired:
                event_id = _cipher("event").decrypt(data["event"].encode()).decode()
                if routes.explicit_reply(route.binding, event_id):
                    state = "replied"
        except (APIException, AgentPermissionDenied, InvalidToken, KeyError, TypeError, ValueError, OSError):
            pass  # Lack of a reply is neither evidence of rejection nor permission to replay.
    if state != "replied" and expired:
        state = "expired"
    elif state == "preparing" and age > timedelta(seconds=60):
        state = "unknown"
    return {"state": state, "label": route.label if route else "Private agent",
            "installationId": route.installation_id if route else None,
            "channelId": route.binding.channel if route else None}


def _read(*, user, case, public_key, include_agents, refresh=False):
    site = _authorize(user, case)
    text = brief(case["category"])
    result = {"agents": [], "delivery": None, "brief": text}
    try:
        community, device = routes.device_context(user, public_key)
    except (APIException, AgentPermissionDenied):
        return result
    row = _get(user, case)
    if not row and not include_agents:
        return result
    choices = routes.choices(user, site, community)
    retry = ""
    if row:
        if row.payload["scope"] != _scope(user, case):
            return result  # Never show a superseded assignment on the new case.
        chosen = next((r for r in choices if r.revision == row.payload["recipient"]), None)
        remote = (refresh and chosen and chosen.direct and row.payload["state"] == "sent"
                  and timezone.now() < row.occurred_at + timedelta(seconds=row.payload["ttl"]))
        if remote:
            live = routes.choices(user, site, community, installation_id=chosen.installation_id, live=True)
            chosen = next((r for r in live if r.revision == chosen.revision), None)
        receipt = _receipt(row, chosen, text, refresh=remote)
        if remote and chosen:
            # A late reply must not restore access to a disconnected private
            # room or an installation that changed during the Matrix read.
            if routes.device_context(user, public_key) != (community, device):
                raise Changed()
            current = routes.choices(user, site, community, installation_id=chosen.installation_id)
            if len(current) != 1 or current[0].revision != chosen.revision:
                raise Changed()
        result["delivery"] = receipt
        if result["delivery"]["state"] != "rejected" or row.payload["attempt"] >= MAX_ATTEMPTS:
            return result
        if row.payload["state"] != "rejected":
            # A crash can leave a rejection only in Grok's local receipt.
            # Only this same route can prove the outcome again at claim time.
            choices = [chosen] if chosen and chosen.routine else []
        retry = row.payload["tx"]
    if include_agents:
        result["agents"] = [{"id": route.installation_id, "label": route.label,
            "provider": route.app_id, "mode": routes.MODE, "inbox": route.inbox,
            "token": _token(user, case, device, route, text, retry), "preview": text} for route in choices]
    return result


def options(*, user, case, public_key):
    """Owner-only server-authored previews. Opening this screen performs no writes or sends."""
    return _read(user=user, case=case, public_key=public_key, include_agents=True)


def status(*, user, case, public_key, refresh=False):
    """Check private receipt metadata. Matrix replies require explicit owner refresh."""
    return _read(user=user, case=case, public_key=public_key, include_agents=False, refresh=refresh)["delivery"]


def _verified_selection(user, case, public_key, token, *, live):
    site = _authorize(user, case)
    installation_id, expected, retry = _open(token)
    community, device = routes.device_context(user, public_key)
    choices = routes.choices(user, site, community, installation_id=installation_id, live=live)
    text = brief(case["category"])
    if (len(choices) != 1 or len(text.encode()) > 2048
            or not secrets.compare_digest(_assignment(user, case, device, choices[0], text), expected)):
        raise Changed()
    return choices[0], text, retry


def _claim(user, case, route, text, retry, key, revalidate):
    """One durable claim per owner/case, independent of tap, installation and device."""
    if not isinstance(key, str) or not re.fullmatch("[a-fA-F0-9-]{36}", key):
        raise ValidationError("Use a unique request ID.")
    key = key.lower()
    try:
        if UUID(key).version != 4 or str(UUID(key)) != key:
            raise ValueError
    except ValueError:
        raise ValidationError("Use a unique request ID.") from None
    fields = _key(user, case)
    request = canonical_hash([fields, key])
    payload = {"recipient": route.revision, "scope": _scope(user, case), "key": request,
               "state": "preparing", "attempt": 1, "tx": secrets.token_hex(24),
               "ttl": 1800 if route.routine else 86400}
    defaults = {"resource": _resource(case["site"].pk), "payload": payload,
                "event_type": EVENT, "occurred_at": timezone.now(),
                "payload_hash": salted_hmac("articles.advice.body", text, algorithm="sha256").hexdigest()}
    # Never contact a provider inside an outer transaction that might roll back.
    with transaction.atomic(durable=True):
        # Erasure, revocation and reset take the same website locks. If one
        # wins before us, there must be no fresh row left after its purge.
        current = revalidate(lock=True)
        if not current or _scope(user, current) != payload["scope"]:
            raise Changed()
        records = AgentEvent.objects.select_for_update()
        if retry:
            row = records.filter(**fields).first()
            if not row:
                raise Changed()
        else:
            row, created = records.get_or_create(**fields, defaults=defaults)
            if created:
                return row, True
        old = row.payload
        if (row.resource != defaults["resource"] or row.event_type != EVENT
                or old["scope"] != payload["scope"] or row.payload_hash != defaults["payload_hash"]):
            raise Changed()
        if (retry and retry == old["tx"] and request != old["key"] and old["attempt"] < MAX_ATTEMPTS
                and timezone.now() < row.occurred_at + timedelta(seconds=old["ttl"])):
            rejected = old["state"] == "rejected" or (
                old["state"] in ("preparing", "unknown") and route.routine and old["recipient"] == route.revision
                and routes.local_delivery(route, old["tx"], text) == "rejected")
            if rejected:
                payload.update(attempt=old["attempt"] + 1, previous={**old, "state": "rejected"})
                row.payload, row.occurred_at = payload, defaults["occurred_at"]
                row.save(update_fields=["payload", "occurred_at"])
                return row, True
        if old["recipient"] != route.revision:
            raise Changed()
        return row, False


def _finish(row, state, event=None):
    # Compare-and-set prevents erasure races from resurrecting an old claim.
    payload = {**row.payload, "state": state}
    if event:
        payload["event"] = _cipher("event").encrypt(event.encode()).decode()
    if not AgentEvent.objects.filter(pk=row.pk, source=SOURCE, payload__tx=row.payload["tx"],
            payload__state="preparing").update(payload=payload):
        raise Changed()
    row.payload = payload


def _measure(case, row, state):
    # "advice" is steps-only. Hash the transaction into the observation's
    # deduplication key. No actor, channel, body or provider is a metric.
    metrics.record(case, "advice", outcome=state, nonce=row.payload["tx"])


def send(*, user, case, public_key, action_token, idempotency_key, revalidate):
    """Dispatch one reviewed advice request. Never retry an uncertain external effect."""
    route, text, retry = _verified_selection(user, case, public_key, action_token, live=False)
    row, created = _claim(user, case, route, text, retry, idempotency_key, revalidate)
    if not created:
        receipt = _receipt(row, route, text)
        _measure(case, row, receipt["state"])
        return receipt
    _measure(case, row, "preparing")
    try:
        # Qualify the live room, then recheck the website authorization, signing
        # device and exact current binding after potentially slow remote reads.
        live, _, _ = _verified_selection(user, case, public_key, action_token, live=True)
        current = revalidate()
        if not current:
            raise Changed()
        route, text, _ = _verified_selection(user, current, public_key, action_token, live=False)
        if live.revision != route.revision or not routes.enabled(route.app_id, direct=route.direct):
            raise Changed()
    except Exception:
        _finish(row, "rejected")  # No call to send_text has happened yet.
        _measure(case, row, "rejected")
        raise

    try:
        receipt = live.transport.send_text(live.binding, text, row.payload["tx"])
        event_id = receipt["event_id"]
        if not isinstance(event_id, str) or not event_id or len(event_id) > 255:
            raise ValueError
    except Exception:  # The DM may already exist. Only trust affirmative transport evidence.
        state = None
        if not route.direct:
            state = routes.local_delivery(route, row.payload["tx"], text)
        _finish(row, state or "unknown")
    else:
        _finish(row, "queued" if route.inbox else "sent", event_id)
    receipt = _receipt(row, route, text)
    # Record only outcomes observed on a command. A GET may observe a later
    # reply, but it must never write an observation, send or restart anything.
    _measure(case, row, receipt["state"])
    return receipt
