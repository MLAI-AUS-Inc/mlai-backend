"""Why a monthly update run stopped, as one of a small fixed set of kinds.

A monthly update can stop for reasons that belong to the founder (the month
had nothing in it, a tool needs reconnecting) or to MLAI (a service was down,
our code failed). Those need different handling:

- A founder-owned stop is the founder's next step, not an incident. Staff are
  not alerted, and the app tells the founder exactly what to add or fix.
- An MLAI-owned stop alerts staff once, under its kind, instead of as a run
  that "stopped without a failure code".
- A stop whose cause is not specific to one month (anything except an empty
  month or one oversized month) pauses the founder's other queued months, so
  one cause does not fail every month in turn.

The Valley worker reports the kind in ``result.failure.kind``. Runs from
before it did are classified from the worker's fixed sentences; anything else
is ``internal``.

This module imports nothing from the rest of the backend, so alert rules and
the run queue can both use it without import cycles.
"""

from __future__ import annotations

STARTUP_UPDATE_WORKFLOW = "startup_monthly_update"

# Founder-owned: the founder can fix these themselves.
NO_FACTS = "no_facts"  # Tools were read, but nothing in them for this month.
NOTHING_TO_READ = "nothing_to_read"  # None of the selected tools could be read.
SOURCES_NEED_ATTENTION = "sources_need_attention"  # A selected tool needs reconnecting or checking.
INPUT_TOO_LARGE = "input_too_large"  # This month's material did not fit; the founder narrows it.

# MLAI-owned: staff fix these.
MODEL_OUTPUT_INVALID = "model_output_invalid"
PROVIDER_QUOTA = "provider_quota"
BACKEND_UNAVAILABLE = "backend_unavailable"
BACKEND_REFUSED = "backend_refused"
CHECKPOINT_TOO_LARGE = "checkpoint_too_large"
WORKER_LOST = "worker_lost"
INTERNAL = "internal"

FOUNDER_KINDS = frozenset({NO_FACTS, NOTHING_TO_READ, SOURCES_NEED_ATTENTION, INPUT_TOO_LARGE})
STAFF_KINDS = frozenset({
    MODEL_OUTPUT_INVALID, PROVIDER_QUOTA, BACKEND_UNAVAILABLE, BACKEND_REFUSED,
    CHECKPOINT_TOO_LARGE, WORKER_LOST, INTERNAL,
})
KINDS = FOUNDER_KINDS | STAFF_KINDS

# Causes that belong to one month only. Every other kind pauses the queue.
MONTH_SPECIFIC_KINDS = frozenset({NO_FACTS, INPUT_TOO_LARGE})

STOPPED_STATUSES = frozenset({"failed", "blocked", "denied"})

# The worker's own fixed sentences, for runs saved before it reported a kind.
_LEGACY_PREFIXES = (
    ("Your connections were checked, but no usable facts", NO_FACTS),
    ("MLAI could not read any of your tools", NOTHING_TO_READ),
    ("Selected sources need attention", SOURCES_NEED_ATTENTION),
    ("Check the selected sources", SOURCES_NEED_ATTENTION),
    ("pulse_context_limit:", INPUT_TOO_LARGE),
)
_LEGACY_CODES = {
    "LLM_INVALID_STRUCTURED_OUTPUT": MODEL_OUTPUT_INVALID,
    "PULSE_CHECKPOINT_TOO_LARGE": CHECKPOINT_TOO_LARGE,
    "pulse_context_limit": INPUT_TOO_LARGE,
}

# What the founder reads for each founder-owned kind.
FOUNDER_MESSAGES = {
    NO_FACTS: (
        "MLAI read your tools but found nothing to report for this month. "
        "Add notes or a document, then try again."
    ),
    NOTHING_TO_READ: (
        "MLAI could not read any of your tools for this month. "
        "Reconnect a tool or add notes or a document, then try again."
    ),
    SOURCES_NEED_ATTENTION: "Some of your tools need attention before MLAI can draft this update. Check them below.",
    INPUT_TOO_LARGE: (
        "This month had more material than MLAI can read in one go. "
        "Choose fewer tools or a shorter period, then try again."
    ),
}


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def is_monthly_update(run) -> bool:
    return getattr(run, "workflow", None) == STARTUP_UPDATE_WORKFLOW


def kind_from_parts(status, failure, error) -> str | None:
    """Classify from the run's status, ``result.failure`` and ``error`` text.

    Separated from :func:`failure_kind` so callers that read only a JSON
    projection (the run queue) need not load the whole result.
    """
    if str(status or "") not in STOPPED_STATUSES:
        return None
    failure = _mapping(failure)
    # A code the backend itself stamps (the checkpoint size stop) wins over a
    # kind the worker may have left from an earlier attempt.
    code = failure.get("code")
    if isinstance(code, str) and code in _LEGACY_CODES:
        return _LEGACY_CODES[code]
    reported = failure.get("kind")
    if isinstance(reported, str) and reported in KINDS:
        return reported
    text = str(error or "").strip()
    for prefix, kind in _LEGACY_PREFIXES:
        if text.startswith(prefix):
            return kind
    return INTERNAL


def failure_kind(run) -> str | None:
    """The kind for a stopped monthly update run, or None for any other run."""
    if run is None or not is_monthly_update(run):
        return None
    return kind_from_parts(getattr(run, "status", None), _mapping(getattr(run, "result", None)).get("failure"),
                           getattr(run, "error", None))


def is_founder_stop(run) -> bool:
    """A monthly run that stopped for a reason the founder fixes. Never a staff incident."""
    return failure_kind(run) in FOUNDER_KINDS


def alert_code(run) -> str:
    """The code a staff alert names for a monthly run that stopped, e.g. ``PULSE_INTERNAL``."""
    kind = failure_kind(run)
    return f"PULSE_{kind.upper()}" if kind else ""


def pauses_queue(kind: str | None) -> bool:
    """Whether a stop of this kind holds the founder's other queued months."""
    return bool(kind) and kind not in MONTH_SPECIFIC_KINDS


def founder_message(run) -> str | None:
    """The founder's sentence for a founder-owned stop, or None to use the general wording."""
    return FOUNDER_MESSAGES.get(failure_kind(run) or "")
