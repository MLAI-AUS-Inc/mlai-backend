"""Roo's one-off "your MLAI Wrapped is ready" DM, sent only when an operator asks.

Operators trigger it by hand: ``manage.py wrapped_roo_notify`` or
``POST admin/wrapped/roo-notify/``. Both are dry runs unless told to send.
It is never scheduled.

The message reuses the member DM path of ``startup_updates/roo_update_reminders.py``.
Verified Public Roo writes to the member's Slack DM. MLAI Chat shows that DM
through the member's own Slack DM mirror grant, so only members with an active
grant are messaged. Members who never connected Chat, or who revoked or paused
the grant, are skipped.

The text holds only the fixed MLAI Chat link ``<chat origin>/wrapped``. That page
opens the signed-in member's own video. The message never carries a
media-intel or storage URL, the video file, or anything about another member.

Once per member per year. The send ledger lives in the ready request's existing
``video`` JSON under ``roo_notice``, so no migration is needed. A ``WrappedEvent``
(``roo_new_year_notice``) is written once a send is sent or ambiguous. That
event guards the year even if the video is later remade, and it is the audit
trail. Posting follows the reminder ledger: claim under a row lock with a
lease, verify Roo's identity, open the DM, re-check eligibility, and only then
post with a stable ``client_msg_id``. A known Slack rate limit is retried with
backoff on a later run. Anything ambiguous after posting begins is quarantined
and never sent again. Posts are spaced ``SEND_INTERVAL_SECONDS`` apart and capped
per run.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .wrapped_models import WrappedEvent, WrappedRequest

logger = logging.getLogger(__name__)

State = WrappedRequest.State
NOTICE_KEY = "roo_notice"
EVENT_KIND = "roo_new_year_notice"
MAX_ATTEMPTS = 5
LEASE = timedelta(minutes=5)
SLACK_TIMEOUT_SECONDS = 10
# Slack allows about one chat.postMessage a second; stay well under it.
SEND_INTERVAL_SECONDS = 1.5
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
# Sent, posting or ambiguous: never post again.
FINAL = frozenset({"sent", "sending", "unknown"})
CHAT_HOSTS = frozenset({"chat.mlai.au", "www.chat.mlai.au", "chat-staging.mlai.au"})
OUTCOMES = ("sent", "retry", "suppressed", "unknown", "skipped", "deferred")


class NotifyError(Exception):
    def __init__(self, code, detail, status=503):
        super().__init__(code)
        self.code, self.detail, self.status = code, detail, status


# ------------------------------------------------------------------ message

def wrapped_link():
    """The member's own Wrapped page in MLAI Chat. It is the only link Roo sends."""
    origin = str(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "").rstrip("/")
    return f"{origin}/wrapped"


def check_link(link):
    """Refuse to send any link other than a first-party MLAI Chat page."""
    parts = urlsplit(link)
    if (parts.scheme != "https" or parts.hostname not in CHAT_HOSTS or parts.port not in (None, 443)
            or parts.username or parts.password or parts.query or parts.fragment or parts.path != "/wrapped"):
        raise NotifyError("chat_link_unconfigured", "COMMUNITY_CHAT_FRONTEND_URL must be the MLAI Chat origin.")
    return link


def message_text(year, link):
    return (
        f"Happy New Year! 🎆 Your MLAI Wrapped {year} is ready. "
        f"Watch your year with MLAI here: {link}\n\n"
        "Thanks for being part of the community this year. See you in the new one! 🦘"
    )


# ---------------------------------------------------------------- selection

def video_ready(row):
    """The same test the member's status uses before it offers a playable video."""
    from . import wrapped_media_intel as maker

    if row.state != State.READY or not row.video or not row.poster:
        return False
    return bool(row.show_id) or not maker.in_media_intel(row.video)


def _notice(row):
    return dict((row.video or {}).get(NOTICE_KEY) or {})


def _notified_this_year(user_id, year):
    return WrappedEvent.objects.filter(kind=EVENT_KIND, request__user_id=user_id, request__year=year).exists()


def _active_grant(user_id):
    """The member's live Slack DM mirror to Public Roo's workspace, or None."""
    from integrations.models import ExternalServiceConnectionStatus, SlackDmMirrorGrant, SlackDmMirrorGrantStatus
    from integrations.services.slack_roo import public_roo_target

    roo = public_roo_target()
    if roo is None:
        return None
    return SlackDmMirrorGrant.objects.filter(
        user_id=user_id,
        user__is_active=True,
        slack_workspace_id=roo[0],
        status=SlackDmMirrorGrantStatus.ACTIVE,
        revoked_at__isnull=True,
        connection__status=ExternalServiceConnectionStatus.CONNECTED,
    ).first()


def _blocker(row, now):
    """Why this request would not be messaged now, or "" when it would."""
    from .onboarding import has_community_access

    if not video_ready(row):
        return "video_not_ready"
    notice = _notice(row)
    if notice.get("status") in FINAL or _notified_this_year(row.user_id, row.year):
        return "already_notified"
    if int(notice.get("attempt_count", 0)) >= MAX_ATTEMPTS:
        return "retry_exhausted"
    retry_at = notice.get("retry_at")
    if retry_at and datetime.fromisoformat(retry_at) > now:
        return "retry_backoff"
    if not has_community_access(row.user):
        return "no_community_access"
    if _active_grant(row.user_id) is None:
        return "no_active_chat_connection"
    return ""


def _rows(year, emails):
    rows = (WrappedRequest.objects.select_related("user")
            .filter(year=year, state=State.READY).order_by("ready_at", "created_at", "pk"))
    if emails:
        match = Q()
        for email in emails:
            match |= Q(user__email__iexact=email)
        rows = rows.filter(match)
    return list(rows)


def _entry(row, reason):
    return {"request_id": str(row.pk), "user_id": str(row.user_id), "email": row.user.email, "reason": reason}


# ------------------------------------------------------------------- ledger

def _roo_client():
    # The SDK default can retry a connection failure after Slack accepted a
    # post. Only this ledger may decide whether a retry is safe.
    from slack_sdk import WebClient

    from integrations.services.slack import SlackService

    return WebClient(token=SlackService.get_client().token, timeout=SLACK_TIMEOUT_SECONDS, retry_handlers=[])


def _save_notice(row, notice):
    row.video = {**row.video, NOTICE_KEY: notice}
    row.save(update_fields=["video", "updated_at"])


def _set_state(request_id, claim, status, **values):
    """Write a result only while our claim still holds a ready request."""
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(pk=request_id).first()
        if row is None or not row.video or _notice(row).get("claim") != claim:
            return None
        _save_notice(row, {**_notice(row), "status": status, **values})
    return row


def _retry(request_id, claim, now, attempt, reason):
    delay = min(3600, 60 * (2 ** max(0, attempt - 1)))
    _set_state(request_id, claim, "retry", reason=reason, retry_at=(now + timedelta(seconds=delay)).isoformat())
    return "retry", reason


def _final(request_id, claim, status, actor, **values):
    row = _set_state(request_id, claim, status, **values)
    if row is not None:
        WrappedEvent.objects.create(request=row, actor=actor, kind=EVENT_KIND,
                                    detail={"status": status, "reason": values.get("reason", "")})
    return row


def _claim(request_id, now):
    """``(claim, row, attempt)``, or ``(None, reason, 0)`` when the request is not ours to send."""
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().select_related("user").filter(pk=request_id).first()
        if row is None:
            return None, "video_not_ready", 0
        # A live claim's lease shows as retry_backoff until it expires.
        reason = _blocker(row, now)
        if reason:
            return None, reason, 0
        notice = _notice(row)
        attempt = int(notice.get("attempt_count", 0)) + 1
        claim = str(uuid.uuid4())
        _save_notice(row, {**notice, "status": "preparing", "claim": claim, "attempt_count": attempt,
                           "retry_at": (now + LEASE).isoformat()})
    return claim, row, attempt


def notify_one(request_id, *, now, link, actor=None, client_factory=None):
    """Send one member's notice. Returns ``(outcome, reason)``."""
    from slack_sdk.errors import SlackApiError

    from integrations.services.slack_roo import public_roo_target

    link = check_link(link)
    claim, row, attempt = _claim(request_id, now)
    if claim is None:
        return "skipped", row
    roo = public_roo_target()
    grant = _active_grant(row.user_id)
    if roo is None or grant is None:
        _set_state(row.pk, claim, "suppressed", reason="no_active_chat_connection", retry_at=None)
        return "suppressed", "no_active_chat_connection"

    # These calls cannot post a message, so they may safely be retried.
    try:
        client = (client_factory or _roo_client)()
        identity = client.auth_test()
        if (identity.get("team_id"), identity.get("user_id")) != roo or not identity.get("ok"):
            return _retry(row.pk, claim, now, attempt, "public_roo_identity_mismatch")
        try:
            opened = client.conversations_open(users=[grant.slack_user_id])
        except SlackApiError as exc:
            reason = "slack_rate_limited" if str(exc.response.get("error") or "") == "ratelimited" else "dm_open_failed"
            return _retry(row.pk, claim, now, attempt, reason)
        channel = str((opened.get("channel") or {}).get("id") or "")
        if not opened.get("ok") or not channel.startswith("D"):
            return _retry(row.pk, claim, now, attempt, "dm_open_failed")
        fresh = _active_grant(row.user_id)
        row.refresh_from_db()
        if fresh is None or fresh.pk != grant.pk or fresh.slack_user_id != grant.slack_user_id:
            _set_state(row.pk, claim, "suppressed", reason="chat_connection_changed")
            return "suppressed", "chat_connection_changed"
        if not video_ready(row):
            _set_state(row.pk, claim, "suppressed", reason="video_not_ready", retry_at=None)
            return "suppressed", "video_not_ready"
    except Exception:  # noqa: BLE001 - nothing was posted; a later run retries
        return _retry(row.pk, claim, now, attempt, "preflight_unavailable")

    if _set_state(row.pk, claim, "sending") is None:
        return "skipped", "claim_replaced"
    try:
        response = client.chat_postMessage(
            channel=channel,
            text=message_text(row.year, link),
            # Stable across rejected requests; the local ledger stays authoritative.
            client_msg_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"wrapped-roo-notice:{row.user_id}:{row.year}:roo")),
            unfurl_links=False,
            unfurl_media=False,
        )
        if not response.get("ok") or not response.get("ts"):
            raise RuntimeError("Unconfirmed Slack delivery")
    except SlackApiError as exc:
        if str(exc.response.get("error") or "") == "ratelimited":
            return _retry(row.pk, claim, now, attempt, "slack_rate_limited")
        _final(row.pk, claim, "unknown", actor, reason="slack_delivery_unconfirmed")
        return "unknown", "slack_delivery_unconfirmed"
    except Exception:  # noqa: BLE001 - ambiguous: quarantined, never sent again
        _final(row.pk, claim, "unknown", actor, reason="slack_delivery_unconfirmed")
        return "unknown", "slack_delivery_unconfirmed"
    _final(row.pk, claim, "sent", actor, reason="", message_ts=str(response["ts"])[:32],
           sent_at=now.isoformat())
    return "sent", ""


# --------------------------------------------------------------------- runs

def run(*, year=None, emails=(), send=False, limit=DEFAULT_LIMIT, actor=None, budget_seconds=None,
        client_factory=None, sleep=None):
    """List, or with ``send`` message, the members whose Wrapped is ready. Rerunning is safe."""
    from . import wrapped

    year = int(year or wrapped.year())
    cleaned = [str(email).strip().lower() for email in emails or ()]
    if any("@" not in email for email in cleaned):
        # A blank filter must never widen a targeted send to everyone.
        raise NotifyError("invalid_emails", "Every email filter must be an email address.", 400)
    emails = sorted(set(cleaned))
    limit = max(1, min(int(limit), MAX_LIMIT))
    link = wrapped_link()
    if send:
        check_link(link)
    now = timezone.now()
    rows = _rows(year, emails)
    found = {row.user.email.lower() for row in rows}
    planned, skipped = [], []
    for row in rows:
        reason = _blocker(row, now)
        (skipped if reason else planned).append(_entry(row, reason))
    result = {
        "mode": "send" if send else "dry_run",
        "year": year,
        "link": link,
        "message": message_text(year, link),
        "would_send": planned,
        "skipped": skipped,
        "unmatched_emails": [email for email in emails if email not in found],
    }
    if not send:
        return result

    counts = {name: 0 for name in OUTCOMES}
    outcomes = []
    deadline = time.monotonic() + budget_seconds if budget_seconds else None
    shared = {}

    def factory():
        # One verified Roo client for the whole run.
        if "client" not in shared:
            shared["client"] = (client_factory or _roo_client)()
        return shared["client"]

    for index, entry in enumerate(planned):
        if index >= limit or (deadline is not None and time.monotonic() >= deadline):
            counts["deferred"] += len(planned) - index
            break
        if index:
            (sleep or time.sleep)(SEND_INTERVAL_SECONDS)
        try:
            outcome, reason = notify_one(entry["request_id"], now=timezone.now(), link=link, actor=actor,
                                         client_factory=factory)
        except Exception as exc:  # noqa: BLE001 - one bad row never stops the run
            logger.warning("wrapped_roo_notice_error request=%s error_type=%s",
                           entry["request_id"], type(exc).__name__)
            outcome, reason = "retry", "error"
        counts[outcome] += 1
        outcomes.append({**entry, "outcome": outcome, "reason": reason})
    logger.info("wrapped_roo_notice_run year=%s actor=%s %s", year, getattr(actor, "pk", None),
                " ".join(f"{name}={value}" for name, value in counts.items()))
    return {**result, "counts": counts, "results": outcomes}
