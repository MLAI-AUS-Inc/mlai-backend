"""Helpers for reconciling durable Content Factory run state.

Content Factory can resume a run that originally returned a precondition failure.
The active snapshot is authoritative at that point: keeping the old blocker fields
in the result makes the run look both running and terminal to API consumers.
"""

from __future__ import annotations

from typing import Any, Mapping

from .run_status_contract import ACTIVE, EXTERNAL_LABELS


RELIABILITY_FIELDS = ("generation", "state_version", "failure", "recovery", "recovery_intents", "budget")


def execution_version(payload):
    """None is a legacy event; malformed versioned events fail closed."""
    if not isinstance(payload, dict):
        return None
    if "generation" not in payload and "state_version" not in payload:
        return None
    values = (payload.get("generation"), payload.get("state_version"))
    if any(type(value) is not int or value < 0 for value in values):
        raise ValueError("generation and state_version must be nonnegative integers")
    return values


def stale_execution_event(saved, incoming, *, saved_status=""):
    current, received = execution_version(saved), execution_version(incoming)
    if current is None:
        return saved_status in {"completed", "cancelled", "denied"} and incoming.get("status") not in (None, "", saved_status)
    if received is None or received < current:
        return True
    if saved_status == "completed" and incoming.get("status") not in (None, "", "completed"):
        return True
    # Cancellation/denial is authoritative within an execution generation.
    if saved_status in {"completed", "cancelled", "denied"} and received[0] <= current[0]:
        return incoming.get("status") != saved_status
    return False


def merge_reliability_fields(result, payload):
    merged = dict(result or {})
    for key in RELIABILITY_FIELDS:
        if key in payload:
            merged[key] = payload[key]
    failure = payload.get("failure")
    if isinstance(failure, dict) and failure:
        for key in ("next_action", "requires_user_action", "retryable"):
            if key in failure:
                merged[key] = failure[key]
    return merged


def reliability_presentation(result, *, status="", workflow="", current_step="", resume_available=False, approval_state=""):
    """Project recovery controls from authoritative terminal and failure state."""
    result = result if isinstance(result, dict) else {}
    failure = result.get("failure") or {}
    recovery = result.get("recovery") or {}
    fields = {key: result[key] for key in RELIABILITY_FIELDS if key in result}
    if failure:
        fields.update(errorCode=failure.get("code"), nextAction=failure.get("next_action"),
                      requiresUserAction=failure.get("requires_user_action"))
    effective_status = status or result.get("status")
    if (effective_status in {"failed", "blocked", "blocked_verification", "completed", "cancelled", "denied"}
            and isinstance(recovery, dict) and recovery.get("status") == "resume_queued"):
        fields["recovery"] = {**recovery, "status": "finished"}
    assembly_repair = (
        effective_status in {"failed", "blocked", "blocked_verification"}
        and workflow in {"article_generation", "direct_generate", "confirmed_topic"}
        and current_step == "assemble_article" and approval_state != "approved"
        and resume_available is True
        and failure.get("code") in {"EDITORIAL_REJECTED", "READER_TASK_REJECTED"}
        and failure.get("step") == "assemble_article"
        and failure.get("retry_policy") == "explicit_action"
    )
    if effective_status in {"completed", "cancelled", "canceled", "denied"} or failure.get("retryable") is False or result.get("retryable") is False:
        fields.update(resumeAvailable=False, retryAvailable=False)
    if assembly_repair:
        # The worker validates the saved review evidence before setting the
        # durable run flag and rechecks original authority on Resume. Preserve
        # that explicit review repair without advertising a generic retry.
        fields.update(resumeAvailable=True, retryAvailable=False)
    if recovery.get("state") == "pending":
        fields.update(resumeAvailable=False, retryAvailable=False, requiresUserAction=False,
                      nextAction="automatic_retry")
    return fields


# Spellings older workers sent for a run that was still working.
LEGACY_ACTIVE_SPELLINGS = frozenset({"pending", "starting", "in_progress"})
# Raw snapshot statuses that mean the worker still owns the run. Snapshot
# merges compare the incoming string, so besides the contract's active
# statuses this accepts the label GET /api/runs reports for them
# ("processing") and the legacy spellings above. It is not the contract's
# ACTIVE: use that for stored ContentFactoryRun.status values.
ACTIVE_SNAPSHOT_STATUSES = ACTIVE | frozenset(EXTERNAL_LABELS[status] for status in ACTIVE) | LEGACY_ACTIVE_SPELLINGS
# service_views imports this name as DURABLE_ACTIVE_RUN_STATUSES.
ACTIVE_RUN_STATUSES = ACTIVE_SNAPSHOT_STATUSES
# "article_revision" and "content_factory_article" start no more: rows of them are history and must be known as articles.
ARTICLE_WORKFLOWS = frozenset(
    {
        "article_generation",
        "article_revision",
        "confirmed_topic",
        "content_factory_article",
        "direct_generate",
    }
)
RESUMABLE_TERMINAL_STATUSES = frozenset(
    {
        "blocked",
        "denied",
        "failed",
        "fallback_ready",
        "manual_blocked",
        "precondition_failed",
        "preview_failed",
    }
)

_OBSOLETE_ACTIVE_BLOCKER_KEYS = frozenset(
    {
        "blocking_code",
        "blockingCode",
        "blocking_reason",
        "blockingReason",
        "content_factory_dispatch_blocked",
        "error",
        "error_code",
        "errorCode",
        "errors",
        "model_adapter_blocking_code",
        "modelAdapterBlockingCode",
        "model_adapter_blocking_reason",
        "modelAdapterBlockingReason",
        "next_action",
        "nextAction",
        "next_required_step",
        "nextRequiredStep",
        "repair_status",
        "repairStatus",
        "requires_user_action",
        "requiresUserAction",
        "retry_available",
        "retryAvailable",
        "retryable",
    }
)
_NESTED_CONTROL_STATE_KEYS = (
    "content_factory_response",
    "contentFactoryResponse",
    "latest_control_response",
    "latestControlResponse",
    "result",
)
_READINESS_STATE_KEYS = (
    "article_system_readiness",
    "articleSystemReadiness",
)


def _normalized_status(value: Any) -> str:
    return str(value or "").strip().lower()


def _mapping_has_obsolete_blocker(value: Mapping[str, Any]) -> bool:
    if any(value.get(key) not in (None, "", [], {}) for key in _OBSOLETE_ACTIVE_BLOCKER_KEYS):
        return True
    return _normalized_status(value.get("status")) in RESUMABLE_TERMINAL_STATUSES


def clear_obsolete_active_run_blockers(
    value: Any,
    *,
    active_status: str = "running",
    current_step: str = "",
) -> dict:
    """Return an active result snapshot without stale terminal/precondition state.

    This deliberately leaves diagnostics and step-level failures alone. They are
    useful evidence for self-healing. Only fields interpreted as the *current* run
    blocker are removed.
    """

    if not isinstance(value, dict):
        return {}
    cleaned = dict(value)
    if cleaned.get("precondition_status") == "precondition_failed":
        # This flag alone makes Chat reopen the old repair on an active draft.
        for key in ("precondition_status", "blocking_reason_code", "repair_error"):
            cleaned.pop(key, None)
    for key in _OBSOLETE_ACTIVE_BLOCKER_KEYS:
        cleaned.pop(key, None)

    normalized_active_status = _normalized_status(active_status) or "running"
    if _normalized_status(cleaned.get("status")) in RESUMABLE_TERMINAL_STATUSES:
        cleaned["status"] = normalized_active_status
    if current_step:
        if "current_step" in cleaned:
            cleaned["current_step"] = current_step
        if "currentStep" in cleaned:
            cleaned["currentStep"] = current_step

    for key in _NESTED_CONTROL_STATE_KEYS:
        nested = cleaned.get(key)
        if isinstance(nested, dict):
            cleaned[key] = clear_obsolete_active_run_blockers(
                nested,
                active_status=normalized_active_status,
                current_step=current_step,
            )

    # Readiness blocks describe why dispatch stopped before orchestration. Once
    # that same run is active they are stale by definition. Drop only blocked
    # readiness payloads; successful readiness/proof metadata remains available.
    for key in _READINESS_STATE_KEYS:
        readiness = cleaned.get(key)
        if isinstance(readiness, dict) and _mapping_has_obsolete_blocker(readiness):
            cleaned.pop(key, None)
    return cleaned


def active_retry_signal(*payloads: Any) -> bool:
    """Whether a snapshot carries Content Factory's exact article-recovery contract."""

    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        if payload.get("precondition_recovered") is True:
            return True
        recovery = payload.get("recovery")
        if isinstance(recovery, dict):
            recovery_status = _normalized_status(recovery.get("status") or recovery.get("state"))
            if recovery_status in {"recovered", "resume_queued", "resumed", "pending"}:
                return True
        for key in ("result", "latest_control_response", "latestControlResponse"):
            nested = payload.get(key)
            if isinstance(nested, dict) and active_retry_signal(nested):
                return True
    return False
