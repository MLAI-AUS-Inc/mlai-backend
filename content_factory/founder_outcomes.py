"""The six things a founder can see about any piece of work (plan F2).

Every founder surface (articles, website setup, monthly updates, security
checks) answers with one of these, chosen by the server, so the apps only
render:

- ``working``: progress, nobody needs to act.
- ``your_turn``: one specific ask and one button; the founder acts.
- ``retrying``: MLAI will try again by itself at ``retryAt``.
- ``fixing``: our team has it, no points charged, and the founder hears from
  us by ``dueBy`` (one Melbourne business day after it stopped).
- ``cant_do_yet``: why, in one sentence, and what does work instead.
- ``done``: the result.

Staff keep the registry codes; this module only maps a decision the server
already made onto the outcome, so it never changes which button shows.
"""
from __future__ import annotations

WORKING, YOUR_TURN, RETRYING, FIXING, CANT_DO_YET, DONE = (
    "working", "your_turn", "retrying", "fixing", "cant_do_yet", "done")
OUTCOMES = (WORKING, YOUR_TURN, RETRYING, FIXING, CANT_DO_YET, DONE)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else (value if isinstance(value, str) and value else None)


def outcome_for_copy(copy_id, state=None) -> str:
    """The outcome of a founder copy id (``contracts/failure-codes.json`` ``founder_copy_ids``)."""
    copy_id = str(copy_id or "")
    if copy_id.startswith("ask_") or state == "your_turn":
        return YOUR_TURN
    if copy_id == "fixing":
        return FIXING
    if copy_id == "stopped":
        # "We couldn't write this one", with what still works (another topic).
        return CANT_DO_YET
    if copy_id.startswith("done_") or state == "done":
        return DONE
    return WORKING


def due_by(stopped_at):
    """When a founder with a ``fixing`` outcome hears from us: one business day after it stopped."""
    if stopped_at is None:
        return None
    from .founder_journey_alerts import ack_due_at
    return ack_due_at(stopped_at)


def with_outcome(decision, *, run=None) -> dict:
    """``decision`` (a journey line) plus ``outcome``, ``retryAt`` and ``dueBy``.

    ``retrying`` replaces ``working`` while the self-heal engine has a next
    attempt booked for the run. ``dueBy`` is stable across polls: it counts
    from the run's last change, not from now.
    """
    decision = dict(decision)
    outcome = outcome_for_copy(decision.get("copyId"), decision.get("state"))
    result = _mapping(getattr(run, "result", None))
    self_heal = _mapping(result.get("self_heal_v1"))
    retry_at = self_heal.get("next_at") if self_heal.get("mode") == "policy" and not self_heal.get("capped") else None
    if outcome in {WORKING, FIXING} and isinstance(retry_at, str) and retry_at:
        outcome = RETRYING
    decision["outcome"] = outcome
    decision["retryAt"] = retry_at if outcome == RETRYING else None
    due = due_by(getattr(run, "updated_at", None)) if outcome == FIXING else None
    decision["dueBy"] = _iso(due)
    if due is not None:
        # The founder hears from us by a day they can hold us to.
        sentence = f"We'll update you by {due_label(due)}."
        body = decision.get("body")
        decision["body"] = f"{body} {sentence}" if isinstance(body, str) and body else sentence
    return decision


def due_label(moment) -> str:
    """"Monday 7 December", in Melbourne time."""
    from zoneinfo import ZoneInfo
    local = moment.astimezone(ZoneInfo("Australia/Melbourne"))
    return f"{local.strftime('%A')} {local.day} {local.strftime('%B')}"


def monthly_due_by(outcome, stopped_at):
    """ISO time a monthly run with a ``fixing`` outcome is due an update, else None."""
    return _iso(due_by(stopped_at)) if outcome == FIXING else None


def monthly_outcome(*, status, kind, founder_can_fix, next_retry_at, held=False) -> str:
    """The outcome of one monthly update run (startup_updates.failure_kinds)."""
    if status == "completed":
        return DONE
    if next_retry_at:
        return RETRYING
    if kind is None:
        return WORKING
    return YOUR_TURN if founder_can_fix else FIXING
