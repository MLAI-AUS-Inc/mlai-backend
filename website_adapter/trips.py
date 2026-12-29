"""One private GitHub attempt per person, startup and website task.

The locked configuration owns the current generation. Only opaque handles enter
the ticket and signed state. A browser's callback is single-use even if the
cache is lost. No launch URL, credential, draft text or session key is saved.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
import re
import secrets
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.dateparse import parse_datetime

from content_factory.models import OrganizationContentConfig
from integrations.services import github_callback_reasons as github
from organizations.models import Organization
from . import authority
from .connecting import CantConnect

KEY = "github_attempts_v1"
PENDING = "github_pending_v1"
ON_THEIR_WAY = "on_their_way"
MAX_RECORDS = 48
STALE = "This GitHub step has ended. Refresh your website and start again."
_TERMINAL = {"expired", "cancelled", "connected", "superseded"}
_HANDLE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PHASES = {github.CANCELLED: "cancelled", github.STATE_EXPIRED: "expired", github.CONNECTED: "connected",
           github.MULTIPLE_REPOS: "choose_project", github.OWNER_APPROVAL_REQUESTED: "waiting_owner"}


def _digest(value):
    return salted_hmac("github-attempt-v1", str(value), algorithm="sha256").hexdigest()


def _intent(organization, value):
    if value is None:
        return {"kind": "website"}
    if isinstance(value, dict):
        if set(value) == {"kind"} and value.get("kind") in ("website", "articles", "connections", "dashboard", "publish", "leaving"):
            return value
        if set(value) == {"kind", "articleId"} and value.get("kind") == "article":
            from founder_articles.publishing import of
            try:
                identifier = UUID(str(value["articleId"]))
            except ValueError:
                pass
            else:
                if of(organization).filter(pk=identifier).exists():
                    return {"kind": "article", "articleId": str(identifier)}
    raise CantConnect("Return to an available article or your website.", 400)


def _time(value):
    try:
        result = parse_datetime(str(value or ""))
        return result if result and timezone.is_aware(result) else None
    except (TypeError, ValueError):
        return None


def _records(system, now):
    """Prune stale records on the next write. Never evict a pending request."""
    raw = (system or {}).get(KEY, {})
    records = {}
    for key, row in raw.items() if isinstance(raw, dict) else ():
        if not isinstance(row, dict) or not (until := _time(row.get("expiresAt"))):
            continue
        if now >= until:
            if row.get("phase") in ("connected", "cancelled", "superseded") or now >= until + timedelta(days=1):
                continue
            row = {**row, "phase": "expired", "callbackReason": github.STATE_EXPIRED, "approval": None}
        records[key] = row
    return records


@contextmanager
def locked(organization, *, create=False):
    """Serialize with target changes, membership changes, callbacks and stops."""
    with transaction.atomic():
        organization = Organization.objects.select_for_update(no_key=True).get(pk=organization.pk)
        configs = OrganizationContentConfig.objects.select_for_update()
        if create:
            config, _ = configs.get_or_create(organization=organization)
        else:
            config = configs.filter(organization=organization).first()
            if config is None:
                yield organization, {}
                return
        system = dict(config.article_system or {})
        records = _records(system, timezone.now())
        yield organization, records
        # A bind can update another part of this same configuration in the transaction.
        config.refresh_from_db(fields=["article_system"])
        pending = {row["githubUserId"]: True for row in records.values() if row.get("phase") == "waiting_owner"
                   and row.get("pickup") and row.get("githubUserId")}
        saved = config.article_system or {}
        if records or pending or KEY in saved or PENDING in saved:
            updated = {**saved, KEY: records, PENDING: pending}
            if saved != updated:
                config.article_system = updated
                config.save(update_fields=["article_system", "updated_at"])


def _find(records, user, company_id=None, attempt_id=None):
    matches = [row for row in records.values()
               if row.get("userId") == str(user.pk)
               and (not company_id or row.get("companyId") == str(company_id))
               and (not attempt_id or row.get("attemptId") == attempt_id)]
    # An unscoped caller must not see another company's status.
    if not company_id and len({row.get("companyId") for row in matches}) != 1:
        return {}
    return max(matches, key=lambda row: row.get("startedAt", ""), default={})


def current(organization, user, company_id=None):
    """Only this viewer's task. A removed article is no longer a return destination."""
    if not authority.may_manage(organization, user, company_id):
        return {}
    system = OrganizationContentConfig.objects.filter(organization=organization).values_list("article_system", flat=True).first()
    row = _find(_records(system, timezone.now()), user, company_id)
    if not row:
        return {}
    try:
        intent = _intent(organization, row.get("returnIntent"))
    except CantConnect:
        intent = {"kind": "website"}
        row = {**row, "returnUnavailable": True}
    result = {key: row[key] for key in ("attemptId", "companyId", "returnIntent", "phase", "callbackReason",
              "startedAt", "lastCheckedAt", "expiresAt", "targetRevision", "githubUserId", "login", "approval",
              "issues", "deliberate", "protected", "returnUnavailable") if key in row}
    if row.get("phase") not in _TERMINAL and row.get("targetRevision") != authority.target_revision(organization):
        result.update(phase="superseded", callbackReason=github.STARTUP_CHANGED)
        for key in ("login", "githubUserId", "approval", "issues"):
            result.pop(key, None)
    if result.get("phase") in ("expired", "cancelled"):
        for key in ("login", "githubUserId", "approval", "issues"):
            result.pop(key, None)
    if result.get("approval"):
        from integrations.services.github_owner_requests import enabled
        approval = result["approval"]
        allowed = enabled() and (not row.get("protected") or authority.enabled())
        result["approval"] = {**approval, "automaticPickup": bool(approval.get("automaticPickup") and allowed)}
    return {**result, "returnIntent": intent}


def shown_intent(organization, trip, article=None):
    """Read the current startup's title on demand. No draft content is stored in a GitHub attempt."""
    intent = {"kind": "article", "articleId": article} if article is not None else trip.get("returnIntent")
    unavailable = {"kind": "website", "unavailable": True}
    if not intent or intent.get("kind") != "article":
        return unavailable if trip.get("returnUnavailable") else intent
    from founder_articles.publishing import of

    try:
        identifier = UUID(str(intent.get("articleId")))
    except ValueError:
        return unavailable
    row = of(organization).filter(pk=identifier).values("document__title").first()
    if not row:
        return unavailable
    return {"kind": "article", "articleId": str(identifier), "title": str(row["document__title"] or "")[:300]}


def can_refresh(trip):
    """The exact phases accepted by a local access check. A completed trip needs a new sign-in."""
    return bool(trip.get("attemptId") and trip.get("callbackReason") not in (github.AUTHORIZATION_FAILED, github.STARTUP_CHANGED)
                and trip.get("phase") in (ON_THEIR_WAY, "waiting_owner", "choose_project", "attention"))


def last(organization, user=None, company_id=None):
    """Legacy screen hint, always scoped to a viewer."""
    row = current(organization, user, company_id) if user else {}
    reason = row.get("callbackReason")
    return "" if reason == github.CONNECTED else reason or (ON_THEIR_WAY if row else "")


def _check(organization, user, row, attempt_id, company_id, session=None):
    authority.require_manager(organization, user, company_id)
    if (not attempt_id or row.get("attemptId") != attempt_id or row.get("phase") in _TERMINAL
            or (session is not None and row.get("protected") and not authority.enabled())
            or not row.get("targetRevision") or (session is not None and row.get("session") != _digest(session))):
        raise CantConnect(STALE)
    authority.assert_current(organization, row["targetRevision"])
    return row


def require(organization, user, attempt_id, company_id=None):
    """Check again under the organisation lock immediately before binding."""
    return _check(organization, user, current(organization, user, company_id), attempt_id, company_id)


def check_visit(organization, user, company_id, observed, *, github_id="", callback_context=None):
    """Compare the initiating visit under the organisation lock, even for a picker with no visit.

    An explicit choice from an already connected site must not finish or
    replace a new sign-in. A later manual check can also consume the same
    attempt while an OAuth callback or owner delivery awaits GitHub.
    """
    system = OrganizationContentConfig.objects.filter(organization=organization).values_list("article_system", flat=True).first()
    row = _find(_records(system, timezone.now()), user, company_id)
    if (row.get("attemptId") != observed.get("attemptId") or row.get("phase") != observed.get("phase")
            or row.get("githubUserId") and github_id and row["githubUserId"] != github_id):
        raise CantConnect(STALE)
    if callback_context is not None:
        if (row.get("stage") != "callback" or row.get("launch") != callback_context.get("launch_id")
                or row.get("session") != _digest(callback_context.get("chat_session_id"))):
            raise CantConnect(STALE)
    if observed.get("delivery"):
        from integrations.services.github_owner_requests import enabled
        if (not enabled() or row.get("phase") != "waiting_owner" or row.get("pickup") != observed.get("pickup")
                or row.get("delivery") != observed["delivery"]):
            raise CantConnect(STALE)


def start(organization, user, company_id, session, data, *, deliberate):
    """Coalesce a repeated start, supersede an earlier visit and issue a fresh ticket nonce."""
    with locked(organization, create=True) as (org, records):
        authority.require_manager(org, user, company_id)
        if not authority.public_url(org):
            raise CantConnect(github.NO_WEBSITE_DETAIL)
        request_id = data.get("requestId")
        versioned = any(key in data for key in ("requestId", "returnIntent", "expectedTargetRevision", "version"))
        protected = authority.enabled()
        if not protected:
            from .publishing import connection_of
            if versioned or deliberate and authority.protected(connection_of(org)):
                raise CantConnect("Setup is paused. You can return to Website later.")
        revision = authority.target_revision(org)
        if versioned:
            allowed = {"version", "company_id", "companyId", "requestId", "returnIntent", "returnTo",
                       "existing_installation", "expectedTargetRevision"}
            if (set(data) - allowed or any(str(data[k]) != str(company_id) for k in ("companyId", "company_id") if k in data)
                    or not isinstance(request_id, str) or not _HANDLE.fullmatch(request_id)
                    or type(data.get("version", 1)) is not int or data.get("version", 1) != 1):
                raise CantConnect("Start again from your website.", 400)
            if data.get("expectedTargetRevision") != revision:
                raise CantConnect(STALE)
        if data.get("returnTo") not in (None, "mobile", "desktop-dev"):
            raise CantConnect("Choose a supported app to return to.", 400)
        if type(data.get("existing_installation", False)) is not bool:
            raise CantConnect("Choose whether to check existing access.", 400)
        intent = _intent(org, data.get("returnIntent"))
        # Both legacy connections and website calls serve this website purpose.
        # Only the explicit Website setup action can initiate private preparation.
        key = _digest((str(user.pk), str(company_id), "website"))
        previous = records.get(key, {})
        now, nonce = timezone.now(), secrets.token_urlsafe(18)
        facts = {"companyId": str(company_id), "userId": str(user.pk), "targetRevision": revision,
                 "session": _digest(session), "returnIntent": intent, "deliberate": deliberate, "protected": protected,
                 "existing": data.get("existing_installation") is True, "returnTo": data.get("returnTo")}
        receipt = _digest(request_id) if request_id else ""
        history = previous.get("recent", [])
        if receipt and receipt == previous.get("receipt"):
            if previous["phase"] != ON_THEIR_WAY or previous.get("stage") == "callback" or any(previous.get(k) != v for k, v in facts.items()):
                raise CantConnect(STALE)
            row = previous
        else:
            if receipt and receipt in history:
                raise CantConnect(STALE)
            if not previous and len(records) >= MAX_RECORDS:
                raise CantConnect("Too many GitHub visits are open. Try again later.", 429)
            row = {**facts, "attemptId": secrets.token_urlsafe(24), "receipt": receipt,
                   "recent": ([*history, previous.get("receipt")] if previous.get("receipt") else history)[-12:],
                   "startedAt": now.isoformat(), "phase": ON_THEIR_WAY, "callbackReason": None,
                   "lastCheckedAt": now.isoformat()}
        row.update(launch=nonce, stage="ticket", expiresAt=(now + timedelta(minutes=5)).isoformat())
        records[key] = row
        from .connection_events import record
        record("start", organization=org.pk, user=user.pk, attempt=row["attemptId"], target=revision,
               outcome="existing" if row["existing"] else "new", platform=row["returnTo"] or "web")
        return {"attempt_id": row["attemptId"], "launch_id": nonce}


def advance(organization, user, company_id, session, context, *, callback=False):
    """Only this launch, this browser session and the correct transition may continue."""
    with locked(organization) as (org, records):
        row = _check(org, user, _find(records, user, company_id), context.get("attempt_id"), company_id, session)
        if (row.get("stage") != ("oauth" if callback else "ticket")
                or row.get("launch") != context.get("launch_id") or row.get("phase") != ON_THEIR_WAY):
            raise CantConnect(STALE)
        row.update(stage="callback" if callback else "oauth", expiresAt=(timezone.now() + timedelta(hours=1)).isoformat())
        return dict(row)


def _finish(row, reason, **facts):
    if reason not in github.REASONS:
        raise ValueError("Unknown GitHub return reason")
    now = timezone.now()
    row.update(facts, callbackReason=reason, phase=_PHASES.get(reason, "attention"), stage="done",
               lastCheckedAt=now.isoformat(), expiresAt=(now + timedelta(days=1)).isoformat())
    if reason == github.OWNER_APPROVAL_REQUESTED:
        from integrations.services.github_owner_requests import REQUEST_DAYS
        row["expiresAt"] = (now + timedelta(days=REQUEST_DAYS)).isoformat()
        row["approval"] = {"since": now.isoformat(), "expiresAt": row["expiresAt"],
                           "automaticPickup": bool(row.get("pickup"))}
    else:
        row.pop("approval", None)
        row.pop("pickup", None)


def ended(organization, reason, *, user, company_id, attempt_id, launch_id=None, **facts):
    """Older callbacks and superseded attempts cannot overwrite a newer outcome."""
    if not attempt_id:
        return False
    with locked(organization) as (org, records):
        row = _find(records, user, company_id, attempt_id)
        if (not row or row.get("phase") in _TERMINAL
                or (launch_id is not None and (row.get("launch") != launch_id or row.get("stage") == "done"))
                or not authority.may_manage(org, user, company_id)):
            return False
        if reason == github.CONNECTED:
            row["targetRevision"] = authority.target_revision(org)
        elif reason != github.STARTUP_CHANGED and row["targetRevision"] != authority.target_revision(org):
            reason = github.STARTUP_CHANGED
        _finish(row, reason, **facts)
        from .connection_events import record
        record("return", organization=org.pk, user=user.pk, attempt=attempt_id, target=row["targetRevision"],
               outcome=reason, platform=row.get("returnTo") or "web")
        return True


def stop(organization, user, attempt_id, company_id=None):
    """End the local wait. This does not cancel a request at GitHub."""
    with locked(organization) as (org, records):
        row = _check(org, user, _find(records, user, company_id), attempt_id, company_id)
        if row["phase"] not in (ON_THEIR_WAY, "waiting_owner", "attention", "choose_project"):
            raise CantConnect(STALE)
        _finish(row, github.CANCELLED)


def cancel_for(organization, user=None):
    """Invalidate work for a departing member or a closed workspace, under its lock."""
    from integrations.services.github_owner_requests import KEY as legacy_key

    with locked(organization) as (org, records):
        # Legacy markers can otherwise reappear if the same user later rejoins.
        config = OrganizationContentConfig.objects.filter(organization=org).only("article_system").first()
        legacy = (config.article_system or {}).get(legacy_key) if config else None
        if isinstance(legacy, dict) and (user is None or str(legacy.get("user_id")) == str(user.pk)):
            config.article_system.pop(legacy_key)
            config.save(update_fields=["article_system", "updated_at"])
        for key, row in list(records.items()):
            if user is None or row.get("userId") == str(user.pk):
                del records[key]
