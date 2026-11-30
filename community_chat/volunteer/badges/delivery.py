"""Daily badge report delivery: one Slack DM from Public Roo per recipient per day (02 §8.3).

Two steps:

- ``queue_deliveries(run, now)`` is the daily job's delivery-row step (7.3).
  Once the day's report is built it writes one ``roo.StaffDigestDelivery`` row
  per recipient (``pending``, or ``skipped`` with ``no_slack_identity``), and
  when nobody, or no owner, can receive it, posts one line to the ops channel.
- ``run_badge_digest_delivery(now)`` is the scheduler runner that sends them.

The send path copies ``startup_updates/roo_update_reminders.py``:

- A row is claimed under ``select_for_update`` with a fresh claim id and a
  five-minute ``preparing`` lease, which a later tick may reclaim after a
  crash. Each claim counts an attempt; a claim past ``MAX_ATTEMPTS`` ends the
  row ``failed_exhausted``.
- The Slack client has a 10 s timeout and no SDK retries: only this ledger
  decides whether a retry is safe.
- ``auth_test`` must be Public Roo (``public_roo_target``), the DM channel id
  must start with ``D``, and the person must still be a recipient just before
  the post (else ``suppressed``).
- ``ratelimited`` gives ``retry``; anything ambiguous after posting begins
  gives ``unknown``, which is never sent again.
- At most ``TICK_LIMIT`` rows a tick, and no new delivery starts once
  ``BUDGET_SECONDS`` of wall clock are spent. Yesterday's rows still go out
  until 12:00 Melbourne; rows still waiting then end ``failed_exhausted`` with
  ``day_expired``.

Off unless ``COMMUNITY_CHAT_BADGES_DAILY_ENABLED``. Never raises and never
returns a failure status (``core.scheduling``).
"""

import hashlib
import json
import logging
import re
import uuid
from collections import Counter
from datetime import time as clock, timedelta
from time import monotonic

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..access import community_id
from ..models import BadgeDigestRun
from .recipients import digest_recipients
from .rules.base import MELBOURNE

logger = logging.getLogger(__name__)

NOTIFICATION = "badge_digest"
MAX_ATTEMPTS = 5
TICK_LIMIT = 20
BUDGET_SECONDS = 20
SLACK_TIMEOUT_SECONDS = 10
LEASE = timedelta(minutes=5)
YESTERDAY_UNTIL = clock(12, 0)
WAITING_STATES = ("pending", "retry", "preparing")
TERMINAL_STATES = frozenset({"sent", "sending", "unknown", "suppressed", "skipped", "failed_exhausted"})
OPS_CHANNEL = re.compile(r"[CGD][A-Z0-9]{8,99}")
OPS_LINE = "Badge report built but nobody can receive it: {reason}"
OUTCOMES = ("sent", "retry", "suppressed", "unknown", "failed_exhausted", "skipped")


def delivery_key(user_id, local_date):
    return f"staff-digest:badges:{user_id}:{local_date.isoformat()}"


def _daily_enabled():
    return bool(getattr(settings, "COMMUNITY_CHAT_BADGES_DAILY_ENABLED", False))


def _ops_client():
    from integrations.services.slack import SlackService

    return SlackService.get_client()


def _post_ops_line(reason):
    """One line to the ops channel. Returns whether it was posted; never raises."""
    channel = str(getattr(settings, "CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID", "") or "").strip()
    if not OPS_CHANNEL.fullmatch(channel):
        logger.warning("badge_digest_unreachable reason=%s ops_channel=unconfigured", reason)
        return False
    try:
        response = _ops_client().chat_postMessage(
            channel=channel, text=OPS_LINE.format(reason=reason), unfurl_links=False, unfurl_media=False,
        )
        return bool(response.get("ok"))
    except Exception as exc:  # noqa: BLE001 - a failed alert is logged, never raised into the scheduler
        logger.warning("badge_digest_ops_line_failed reason=%s error_type=%s", reason, type(exc).__name__)
        return False


def queue_deliveries(run, now=None):
    """Write the day's delivery rows for a built report, once. Returns a summary dict.

    Idempotent: rows are keyed ``staff-digest:badges:{user_id}:{local_date}``
    and the summary is kept in ``run.payload["delivery"]``, so a second call
    for the same report changes nothing and posts no second ops line.
    """
    from roo.models import StaffDigestDelivery

    now = now or timezone.now()
    payload = dict(run.payload or {})
    if isinstance(payload.get("delivery"), dict):
        return dict(payload["delivery"], already_queued=True)
    recipients = digest_recipients()
    reachable = [recipient for recipient in recipients if recipient.slack_id]
    reason = ""
    if not reachable:
        reason = "no_reachable_recipients"
    elif not any(recipient.is_owner for recipient in reachable):
        reason = "no_reachable_owner"
    created = 0
    for recipient in recipients:
        state, why = ("pending", "") if recipient.slack_id else ("skipped", "no_slack_identity")
        _, made = StaffDigestDelivery.objects.get_or_create(
            idempotency_key=delivery_key(recipient.user_id, run.local_date),
            defaults=dict(recipient_id=recipient.user_id, notification=NOTIFICATION,
                          local_date=run.local_date, state=state, reason=why),
        )
        created += int(made)
    summary = dict(queued_at=now.isoformat(), recipients=len(recipients), reachable=len(reachable),
                   no_slack_identity=len(recipients) - len(reachable), created=created, reason=reason)
    attention = dict(payload.get("needs_attention") or {})
    attention["no_slack_identity"] = summary["no_slack_identity"]
    payload["needs_attention"] = attention
    payload["delivery"] = summary
    BadgeDigestRun.objects.filter(pk=run.pk).update(payload=payload, updated_at=timezone.now())
    run.payload = payload
    if reason:
        _post_ops_line(reason)
    return summary


def _ensure_queued(today, now):
    """Queue today's rows if the daily job built the report but did not get to queue them."""
    run = (BadgeDigestRun.objects.filter(community=community_id(), local_date=today, complete=True)
           .exclude(payload__has_key="delivery").first())
    if run is not None:
        queue_deliveries(run, now)


def _expire(today, local, now):
    """End rows still waiting past their window: yesterday's at 12:00, anything older at once."""
    from roo.models import StaffDigestDelivery

    cutoff = today if local.time() >= YESTERDAY_UNTIL else today - timedelta(days=1)
    return StaffDigestDelivery.objects.filter(
        notification=NOTIFICATION, local_date__lt=cutoff, state__in=WAITING_STATES,
    ).update(state="failed_exhausted", reason="day_expired", updated_at=now)


def _dates(local):
    today = local.date()
    return [today] if local.time() >= YESTERDAY_UNTIL else [today, today - timedelta(days=1)]


def _due(query, now):
    return query.filter(Q(state="pending") | Q(state__in=("retry", "preparing"), retry_at__lte=now))


def _roo_client():
    # The SDK default can retry a connection failure after Slack accepted a
    # post. Only this delivery ledger may decide whether a retry is safe.
    from slack_sdk import WebClient

    from integrations.services.slack import SlackService

    return WebClient(token=SlackService.get_client().token, timeout=SLACK_TIMEOUT_SECONDS, retry_handlers=[])


def _set_state(delivery_id, claim, state, **values):
    """Write a result only while our claim still holds the row."""
    from roo.models import StaffDigestDelivery

    with transaction.atomic():
        row = StaffDigestDelivery.objects.select_for_update().filter(pk=delivery_id).first()
        if row is None or str(row.claim) != claim:
            return False
        row.state = state
        fields = ["state", "updated_at"]
        for name, value in values.items():
            setattr(row, name, value)
            fields.append(name)
        row.save(update_fields=fields)
    return True


def _retry(delivery_id, claim, now, attempt, reason):
    delay = min(3600, 60 * (2 ** max(0, attempt - 1)))
    _set_state(delivery_id, claim, "retry", reason=reason, retry_at=now + timedelta(seconds=delay))
    return "retry"


def _claim(delivery_id, now, dates):
    """``(claim, row)`` on success, or ``(outcome, None)`` when the row is not ours to send."""
    from roo.models import StaffDigestDelivery

    with transaction.atomic():
        row = _due(StaffDigestDelivery.objects.select_for_update().filter(
            pk=delivery_id, notification=NOTIFICATION, local_date__in=dates,
        ), now).first()
        if row is None:
            return "not_due", None
        attempt = row.attempt_count + 1
        if attempt > MAX_ATTEMPTS:
            row.state, row.reason, row.claim = "failed_exhausted", "retry_exhausted", None
            row.save(update_fields=["state", "reason", "claim", "updated_at"])
            return "failed_exhausted", None
        claim = uuid.uuid4()
        row.state, row.claim, row.attempt_count, row.retry_at = "preparing", claim, attempt, now + LEASE
        row.save(update_fields=["state", "claim", "attempt_count", "retry_at", "updated_at"])
    return str(claim), row


def _recipient(user_id):
    found = digest_recipients([user_id])
    return found[0] if found else None


def deliver_one(delivery_id, *, now, dates, client_factory):
    """Send one claimed row. Returns its outcome (a state name, ``not_due`` or ``claim_replaced``)."""
    from slack_sdk.errors import SlackApiError

    from integrations.services.slack_roo import public_roo_target

    claim, row = _claim(delivery_id, now, dates)
    if row is None:
        return claim
    attempt = row.attempt_count
    roo = public_roo_target()
    if roo is None:
        _set_state(row.pk, claim, "skipped", reason="public_roo_not_configured")
        return "skipped"
    run = BadgeDigestRun.objects.filter(community=community_id(), local_date=row.local_date, complete=True).first()
    if run is None:
        _set_state(row.pk, claim, "skipped", reason="report_missing")
        return "skipped"
    recipient = _recipient(row.recipient_id)
    if recipient is None:
        _set_state(row.pk, claim, "suppressed", reason="no_longer_recipient")
        return "suppressed"
    if not recipient.slack_id:
        _set_state(row.pk, claim, "skipped", reason="no_slack_identity")
        return "skipped"

    # These calls cannot post a message, so they may safely be retried.
    try:
        client = client_factory()
        identity = client.auth_test()
        if (identity.get("team_id"), identity.get("user_id")) != roo or not identity.get("ok"):
            return _retry(row.pk, claim, now, attempt, "public_roo_identity_mismatch")
        try:
            opened = client.conversations_open(users=[recipient.slack_id])
        except SlackApiError as exc:
            if str(exc.response.get("error") or "") == "ratelimited":
                return _retry(row.pk, claim, now, attempt, "slack_rate_limited")
            return _retry(row.pk, claim, now, attempt, "dm_open_failed")
        channel = str((opened.get("channel") or {}).get("id") or "")
        if not opened.get("ok") or not channel.startswith("D"):
            return _retry(row.pk, claim, now, attempt, "dm_open_failed")
        fresh = _recipient(row.recipient_id)
        if fresh is None or fresh.slack_id != recipient.slack_id:
            _set_state(row.pk, claim, "suppressed", reason="no_longer_recipient")
            return "suppressed"
    except Exception:  # noqa: BLE001 - nothing was posted; the ledger retries
        return _retry(row.pk, claim, now, attempt, "preflight_unavailable")

    from .actions import signer_for
    from .digest import render_blocks

    # Signed per recipient: a button only works for the person it was sent to.
    sign = signer_for(fresh.slack_id) if fresh.source != "report_only" else None
    text, blocks = render_blocks(run, {"source": fresh.source}, sign=sign)
    digest_sha = hashlib.sha256(json.dumps(blocks, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if not _set_state(row.pk, claim, "sending", channel_id=channel[:32], payload_sha256=digest_sha):
        return "claim_replaced"
    try:
        response = client.chat_postMessage(
            channel=channel,
            text=text,
            blocks=blocks,
            # Stable across rejected requests; the local ledger stays authoritative.
            client_msg_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{row.idempotency_key}:roo")),
            unfurl_links=False,
            unfurl_media=False,
        )
        if not response.get("ok") or not response.get("ts"):
            raise RuntimeError("Unconfirmed Slack delivery")
    except SlackApiError as exc:
        if str(exc.response.get("error") or "") == "ratelimited":
            return _retry(row.pk, claim, now, attempt, "slack_rate_limited")
        _set_state(row.pk, claim, "unknown", reason="slack_delivery_unconfirmed")
        return "unknown"
    except Exception:  # noqa: BLE001 - ambiguous: quarantined, never sent again
        _set_state(row.pk, claim, "unknown", reason="slack_delivery_unconfirmed")
        return "unknown"
    _set_state(row.pk, claim, "sent", message_ts=str(response["ts"])[:32], reason="")
    return "sent"


def run_badge_digest_delivery(now=None, *, client_factory=None):
    """Scheduler runner for the report's Slack DMs. Always returns a status dict; never raises."""
    if not _daily_enabled():
        return {"status": "disabled"}
    from roo.models import StaffDigestDelivery

    now = now or timezone.now()
    local = timezone.localtime(now, MELBOURNE)
    counts = Counter()
    errors = Counter()
    for step in (lambda: _ensure_queued(local.date(), now),
                 lambda: counts.update(expired=_expire(local.date(), local, now))):
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - reported, never raised into the scheduler
            errors[type(exc).__name__] += 1
    dates = _dates(local)
    try:
        ids = list(_due(StaffDigestDelivery.objects.filter(notification=NOTIFICATION, local_date__in=dates), now)
                   .order_by("local_date", "pk").values_list("pk", flat=True)[:TICK_LIMIT])
    except Exception as exc:  # noqa: BLE001
        errors[type(exc).__name__] += 1
        ids = []
    shared = {}

    def factory():
        if "client" not in shared:
            shared["client"] = (client_factory or _roo_client)()
        return shared["client"]

    deadline = monotonic() + BUDGET_SECONDS
    for index, delivery_id in enumerate(ids):
        if monotonic() >= deadline:
            counts["deferred"] += len(ids) - index
            break
        try:
            counts[deliver_one(delivery_id, now=now, dates=dates, client_factory=factory)] += 1
        except Exception as exc:  # noqa: BLE001 - one bad row never stops the tick
            errors[type(exc).__name__] += 1
            logger.warning("badge_digest_delivery_error error_type=%s", type(exc).__name__)
    result = {name: counts.get(name, 0) for name in OUTCOMES}
    result.update(expired=counts.get("expired", 0), deferred=counts.get("deferred", 0))
    if errors:
        result["row_errors"] = dict(sorted(errors.items()))
    trouble = errors or any(result[name] for name in ("retry", "unknown", "failed_exhausted", "expired", "deferred"))
    return {"status": "partial" if trouble else "completed", **result}
