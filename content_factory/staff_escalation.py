"""The escalation ladder as data on each staff console item (plan 7.6, F10).

Nothing here sends. Each rung names the existing sender that acts on it:

- a generic stop: a staff alert at once (``no_generic_stop``);
- a failed run: a staff alert after :data:`FAILED_RUN_AFTER` (the stuck sweep,
  ``founder_stuck_alerts.run_stuck_after()``; six hours until
  ``ARTICLES_STAFF_ESCALATION_LADDER_ENABLED`` is on);
- an unanswered ask: founder reminders at 24 and 72 hours and one staff alert
  at the ask's threshold, all from E7's ladder (``founder_transitions``); no
  second sender;
- anything still waiting on us after :data:`OWNER_AFTER`: one owner escalation
  through the stuck sweep (same channel, same kill switch), sent only with
  ``ARTICLES_STAFF_ESCALATION_LADDER_ENABLED`` (shadow until then).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from django.utils import timezone

GENERIC_AFTER = timedelta(0)
FAILED_RUN_AFTER = timedelta(hours=2)
OWNER_AFTER = timedelta(hours=48)
# The owner rung is only sent for a stop that crossed 48 hours within this
# horizon, so switching it on does not page the owner for months-old history.
OWNER_HORIZON = timedelta(days=7)


def _moment(value):
    if isinstance(value, datetime):
        return value if timezone.is_aware(value) else None
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
        return moment if timezone.is_aware(moment) else None
    return None


def _rung(rung_id, due, *, now, sender):
    reached = now >= due
    return {"id": rung_id, "dueAt": due.isoformat(), "reached": reached, "done": reached, "sender": sender}


def condition_kind(condition) -> str:
    """A stop that is ours with no founder story (generic, unregistered, ask-less), or a failed run."""
    from .no_generic_stop import generic_stop_reason
    return "failed_run" if generic_stop_reason(condition.code or None) is None else "generic_or_internal_stop"


def _stop_rungs(condition, kind, *, now):
    from .founder_stuck_alerts import escalation_ladder_enabled, run_stuck_after
    since = condition.stuck_since
    # The wait the stuck sweep really uses (two hours once the ladder is on, six in shadow).
    first, sender = (run_stuck_after(), "founder_stuck") if kind == "failed_run" else (GENERIC_AFTER, "generic_stop_alert")
    return since, [_rung("staff_alert", since + first, now=now, sender=sender),
                   _rung("owner", since + OWNER_AFTER, now=now,
                         sender="founder_stuck" if escalation_ladder_enabled() else "shadow_not_sent")]


def _ask_rungs(ask, since, *, now):
    from .founder_transitions import REMINDER_HOURS, staff_threshold
    rungs = [_rung(f"founder_reminder_{hours}h", since + timedelta(hours=hours), now=now, sender="ask_ladder")
             for hours in REMINDER_HOURS]
    rungs.append(_rung("staff_alert", since + timedelta(hours=staff_threshold(ask)), now=now, sender="ask_ladder"))
    return sorted(rungs, key=lambda rung: rung["dueAt"])


def _shape(kind, since, rungs, *, now, **extra):
    reached = [rung for rung in rungs if rung["reached"]]
    upcoming = [rung for rung in rungs if not rung["reached"]]
    return {"kind": kind, "since": since.isoformat(), "ageMinutes": max(0, int((now - since).total_seconds() // 60)),
            "rung": reached[-1]["id"] if reached else None,
            "next": {"id": upcoming[0]["id"], "dueAt": upcoming[0]["dueAt"]} if upcoming else None,
            "rungs": rungs, **extra}


def ladder(*, now, stuck=(), ask=None, ask_since=None) -> dict | None:
    """The startup's escalation state: its oldest wait on us, else its founder ask, else None."""
    if stuck:
        condition = min(stuck, key=lambda item: item.stuck_since)
        kind = condition_kind(condition)
        since, rungs = _stop_rungs(condition, kind, now=now)
        return _shape(kind, since, rungs, now=now, waitingOn="mlai", stopCode=condition.code or None,
                      step=condition.step, conditions=len(stuck))
    since = _moment(ask_since)
    if ask and since is not None:
        return _shape("unanswered_ask", since, _ask_rungs(ask, since, now=now), now=now, waitingOn="founder", ask=ask)
    return None


def ask_since(config, ask) -> datetime | None:
    """When the founder's current ``ask`` began, from E7's stored notices (no query)."""
    if not ask:
        return None
    strategy = getattr(config, "pillar_strategy", None)
    notices = strategy.get("founder_notices") if isinstance(strategy, dict) else None
    last = notices.get("last") if isinstance(notices, dict) else None
    moments = [_moment(entry.get("at")) for entry in (last or {}).values()
               if isinstance(entry, dict) and entry.get("state") == "your_turn" and entry.get("ask") == ask]
    moments = [moment for moment in moments if moment is not None]
    return min(moments) if moments else None


def owner_escalations(conditions, *, now):
    """The stuck conditions due their one owner escalation now (48 hours, within the horizon)."""
    from dataclasses import replace
    due = []
    for condition in conditions:
        age = now - condition.stuck_since
        if OWNER_AFTER <= age < OWNER_AFTER + OWNER_HORIZON:
            due.append(replace(condition, slot=f"{condition.slot}-owner",
                               details={**condition.details, "escalation": "owner"}))
    return due
