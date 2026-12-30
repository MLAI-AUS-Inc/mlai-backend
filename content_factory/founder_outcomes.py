"""The five things a founder can see about their monthly update (plan F2).

The server chooses one, so the apps only render:

- ``working``: progress, nobody needs to act.
- ``your_turn``: one specific ask and one button; the founder acts.
- ``retrying``: MLAI will try again by itself at the next retry time.
- ``fixing``: our team has it, no points charged, and the founder hears from
  us one Melbourne business day after it stopped.
- ``done``: the result.
"""
from __future__ import annotations

WORKING, YOUR_TURN, RETRYING, FIXING, DONE = "working", "your_turn", "retrying", "fixing", "done"


def monthly_due_by(outcome, stopped_at):
    """ISO time a monthly run with a ``fixing`` outcome is due an update, else None."""
    if outcome != FIXING or stopped_at is None:
        return None
    from .founder_journey_alerts import ack_due_at
    return ack_due_at(stopped_at).isoformat()


def monthly_outcome(*, status, kind, founder_can_fix, next_retry_at, held=False) -> str:
    """The outcome of one monthly update run (startup_updates.failure_kinds)."""
    if status == "completed":
        return DONE
    if next_retry_at:
        return RETRYING
    if kind is None:
        return WORKING
    return YOUR_TURN if founder_can_fix else FIXING
