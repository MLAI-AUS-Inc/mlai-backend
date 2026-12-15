"""Setup doctor, stage 2: apply a named repair with no person, once, inside the founder's consent.

``ARTICLES_SETUP_DOCTOR_REPAIRS_ENABLED`` (off by default) lets the repairs in
``REOPEN_REPAIRS`` run. Each name is a ``repair`` of ``website_setup_doctor.CAUSES``.

``next_approach`` and ``restart_setup`` re-open a preparation that stopped on
a failure of ours. Until 11 Dec 2026 such a stop was handed to the founder as
"open the run" or "retry"; five startups sat behind those buttons for 9 to 43
days. The repair is the staff console's ``reset_setup`` (the founder's own Try
again under the founder who authorised the website, then a fresh scan), with
every guard that action has: the setup dispatch cap, the scan budget, the
daily pull request cap, a founder's turn, and staff ownership. It never
approves or merges anything.

A repair runs once per stop (cause and stop code) and at most
``MAX_PER_PREPARATION`` times per preparation chain. After that
``website_setup_doctor`` reports ``repairs_exhausted`` and staff own it.
Every attempt, applied or refused, is recorded on the operation's receipt
(``doctor_repairs_v1``) without moving ``updated_at``.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from . import website_setup_doctor as doctor
from .activation import mapping

logger = logging.getLogger(__name__)

RECEIPT_KEY = doctor.REPAIRS_KEY
MAX_PER_PREPARATION = doctor.MAX_REPAIRS
SWEEP_INTERVAL_SECONDS = 600
THROTTLE_KEY = "setup_doctor_repairs:last_sweep"
# One restart at a time. On 11 Dec 2026 the first passes re-opened five
# preparations in ten minutes; their setup runs crowded Content Factory's
# small server and every one failed on capacity (sandbox expired, sandbox
# unavailable, verification queue busy). The next is re-opened only when the
# last one has stopped or finished, and never sooner than ``REPAIR_SPACING``.
MAX_PER_SWEEP = 1
REPAIR_SPACING_SECONDS = 30 * 60
IN_FLIGHT_FOR = 2 * 60 * 60
LAST_APPLIED_KEY = "setup_doctor_repairs:last_applied"
REOPEN_REPAIRS = frozenset({"next_approach", "restart_setup"})
HISTORY_LIMIT = 10


def enabled_repairs() -> frozenset:
    return REOPEN_REPAIRS if getattr(settings, "ARTICLES_SETUP_DOCTOR_REPAIRS_ENABLED", False) is True else frozenset()


FOUNDER_MESSAGE = "We're finishing your articles page setup. Nothing is needed from you."


def queued_for(op, receipt) -> bool:
    """Whether the next sweep will re-open this stopped preparation. Reads ``op`` and ``receipt`` only.

    True means the founder is not asked to press anything: the stop is a
    failure of ours, it offers nothing but our own button back, no cap holds
    it, and this stop has not been repaired before.
    """
    from . import website_prepare_setup_cap as setup_cap
    from .website_prepare_counters import at_cap

    if not enabled_repairs() or op.action != "prepare" or op.state not in doctor.STOPPED:
        return False
    receipt = mapping(receipt)
    failure = mapping(receipt.get("failure"))
    failure_class = str(failure.get("failure_class") or receipt.get("failure_class") or "")
    action = str(mapping(receipt.get("user_action")).get("id") or "")
    if failure_class not in doctor.OUR_CLASSES | {"transient"} or (action and action not in doctor.HANDBACK_ACTIONS):
        return False
    if at_cap(receipt) or setup_cap.HELD_KEY in receipt or receipt.get("status") in {"staff_fixing", "cant_be_done_yet"}:
        return False
    applied = [row for row in doctor.repair_history(op) if row.get("outcome") == "applied"]
    code = str(failure.get("code") or receipt.get("reason_code") or receipt.get("error_code") or "")
    return len(applied) < MAX_PER_PREPARATION and not any(str(row.get("stop") or "").endswith(f":{code}") for row in applied)


def founder_view(receipt) -> dict:
    """The founder's copy of a queued stop: ours, in hand, and nothing to press."""
    receipt = {key: value for key, value in mapping(receipt).items() if key != "user_action"}
    failure = receipt.get("failure")
    if isinstance(failure, dict):
        receipt["failure"] = {**failure, "failure_class": "repairable", "retryable": False, "user_action": None,
                              "user_message": FOUNDER_MESSAGE}
    receipt.update(owner_can_retry=False, retryable=False, failure_class="repairable", status="needs_attention",
                   message=FOUNDER_MESSAGE, doctor_repair="queued")
    return receipt


def _stop_key(verdict, facts) -> str:
    return f"{verdict['cause']}:{facts.get('stop_code') or ''}"[:200]


def _record(op_pk, entry, *, carry=()):
    from .website_models import WebsiteConnectionOperation
    with transaction.atomic():
        current = WebsiteConnectionOperation.objects.select_for_update().filter(pk=op_pk).first()
        if current is None:
            return
        receipt = dict(mapping(current.receipt))
        history = [row for row in (receipt.get(RECEIPT_KEY) or []) if isinstance(row, dict)] if isinstance(receipt.get(RECEIPT_KEY), list) else []
        receipt[RECEIPT_KEY] = [*carry, *history, entry][-HISTORY_LIMIT:]
        WebsiteConnectionOperation.objects.filter(pk=current.pk).update(receipt=receipt)


def apply(connection, verdict, facts, *, now=None) -> dict:
    """Apply ``verdict``'s repair to ``connection``'s newest preparation, or say why not."""
    from .staff_operation_actions import OperationActionRefused, _refusal, _reset_setup
    from .website_contract import WebsiteAuthorityError

    now = now or timezone.now()
    repair = verdict.get("repair")
    if repair not in enabled_repairs():
        return {"outcome": "skipped", "reason": "repair_not_enabled"}
    op = connection.operations.filter(generation=connection.generation, action="prepare").order_by("-created_at", "-pk").first()
    if op is None:
        return {"outcome": "skipped", "reason": "no_preparation"}
    history = doctor.repair_history(op)
    key = _stop_key(verdict, facts)
    applied = [row for row in history if row.get("outcome") == "applied"]
    if any(row.get("stop") == key for row in applied):
        return {"outcome": "skipped", "reason": "already_tried"}
    if len(applied) >= MAX_PER_PREPARATION:
        return {"outcome": "skipped", "reason": "repair_limit"}
    entry = {"repair": repair, "stop": key, "at": now.isoformat(), "from_state": op.state}
    reason, founder = _refusal(op, "reset_setup", now=now)
    reopened = op
    if not reason:
        try:
            reopened = _reset_setup(op, founder, now=now, by_user=None)
        except OperationActionRefused as exc:
            reason = exc.reason
        except WebsiteAuthorityError as exc:
            reason = f"refused:{exc.code}"
    if reason:
        # A refusal is remembered for this stop only while it is the newest row, so a
        # lifted cap lets the next sweep try; the log line is the durable trace.
        logger.info("setup_doctor_repair_refused operation=%s repair=%s reason=%s", op.pk, repair, reason)
        return {"outcome": "refused", "reason": reason}
    done = {**entry, "outcome": "applied", "to_operation_id": str(reopened.pk)}
    _record(op.pk, done)
    if reopened.pk != op.pk:
        # The successor carries the chain's history, so the limit follows the preparation.
        _record(reopened.pk, done, carry=applied)
    logger.info("setup_doctor_repair_applied operation=%s successor=%s repair=%s stop=%s", op.pk, reopened.pk, repair, key)
    return {"outcome": "applied", "operationId": str(reopened.pk)}


def _restart_in_flight(now) -> bool:
    """Whether a preparation this doctor re-opened in the last two hours is still working."""
    from datetime import timedelta
    from django.db.models import F
    from django.utils.dateparse import parse_datetime
    from .website_models import WebsiteConnectionOperation

    working = (WebsiteConnectionOperation.objects
               .filter(action="prepare", generation=F("connection__generation"), state__in=("pending", "running"),
                       receipt__has_key=RECEIPT_KEY, updated_at__gte=now - timedelta(seconds=IN_FLIGHT_FOR))
               .values_list("receipt", flat=True)[:50])
    for receipt in working:
        for row in mapping(receipt).get(RECEIPT_KEY) or []:
            stamp = parse_datetime(str(row.get("at") or "")) if isinstance(row, dict) and row.get("outcome") == "applied" else None
            if stamp is not None and (now - stamp).total_seconds() < IN_FLIGHT_FOR:
                return True
    return False


def run_setup_doctor_repair_sweep(now=None) -> dict:
    """One bounded pass: repair up to ``MAX_PER_SWEEP`` stale stops that are ours. Never raises."""
    from .website_models import WebsiteConnection

    repairs = enabled_repairs()
    if not repairs:
        return {"status": "disabled"}
    if not cache.add(THROTTLE_KEY, "1", SWEEP_INTERVAL_SECONDS):
        return {"status": "throttled"}
    now = now or timezone.now()
    counts = {"applied": 0, "refused": 0, "skipped": 0}
    try:
        if cache.get(LAST_APPLIED_KEY) or _restart_in_flight(now):
            return {"status": "paced", **counts}
        report = doctor.report(limit=200, now=now)
        for row in report["startups"]:
            if counts["applied"] >= MAX_PER_SWEEP:
                break
            if row["owner"] != "us" or row["repair"] not in repairs or not row["stale"]:
                continue
            connection = WebsiteConnection.objects.select_related("organization").filter(pk=row["connectionId"]).first()
            if connection is None:
                continue
            facts = doctor.collect(connection, now=now)
            verdict = doctor.diagnose(facts)
            if verdict["cause"] != row["cause"]:
                continue
            try:
                outcome = apply(connection, verdict, facts, now=now)["outcome"]
            except Exception:  # one startup's fault never stops the pass
                logger.exception("setup_doctor_repair_failed connection=%s", connection.pk)
                outcome = "refused"
            counts[outcome] += 1
            if outcome == "applied":
                cache.set(LAST_APPLIED_KEY, "1", REPAIR_SPACING_SECONDS)
    except Exception:
        logger.exception("setup_doctor_repair_sweep_failed")
        return {"status": "failed", **counts}
    return {"status": "ran", **counts}
