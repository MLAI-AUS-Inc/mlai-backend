"""Fenced execution and safe recovery using existing locked run JSON."""

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from content_factory.run_ownership import OWNER_RESULT_KEY
from startup_updates.revisions import RevisionConflict


# Matches the worker's structured-output failure contract.
PULSE_STRUCTURED_OUTPUT_ERROR = "LLM_INVALID_STRUCTURED_OUTPUT"
PULSE_CHECKPOINT_SIZE_ERROR = "PULSE_CHECKPOINT_TOO_LARGE"


def blocked_by_checkpoint_size(run):
    """Distinguish a stopped size failure from Pulse's other blocked states."""
    failure = (run.result or {}).get("failure")
    return run.status == "blocked" and isinstance(failure, dict) and failure.get("code") == PULSE_CHECKPOINT_SIZE_ERROR


def require_worker_ownership(run):
    """Retained journal ownership excludes Valley even when an earlier token still matches."""
    if OWNER_RESULT_KEY in (run.result or {}):
        raise RevisionConflict("The backend owns execution for this run.")


def validate_execution(run, token, *, required=False):
    """Reject expired workers, including legacy writes once a run is fenced."""
    from startup_updates.run_queue import is_held

    require_worker_ownership(run)
    if is_held(run):
        raise RevisionConflict("This draft is waiting for another month to finish.")
    current = (run.result or {}).get("_pulse_execution", {}).get("token")
    if required and current is None:
        raise RevisionConflict("Claim worker execution before using this Pulse endpoint.")
    if current is not None and str(token or "") != str(current):
        raise RevisionConflict("This worker execution was superseded.")


def resume_refusal(run, *, resume=True):
    """Why claiming this run would be refused, or None when it would be accepted.

    The single source of truth for both :func:`claim_execution` and the
    founder's "Try again" button, so the button is only offered when the
    retry will be accepted.
    """
    from startup_updates.run_queue import is_held

    if OWNER_RESULT_KEY in (run.result or {}):
        return "The backend owns execution for this run."
    if run.status in {"completed", "cancelled", "denied"}:
        return "This run cannot resume."
    if is_held(run):
        return "This draft is waiting for another month to finish."
    if run.status in {"failed", "blocked"}:
        if not resume or not run.resume_available:
            return "Explicit safe recovery is required."
        from startup_updates.models import MonthlyUpdateDraft

        request = run.run_request or {}
        saved = request.get("saved_revisions") or {}
        if request.get("update_id") and not saved:
            draft = MonthlyUpdateDraft.objects.filter(
                pk=request["update_id"], organization_id=run.organization_id
            ).first()
            if draft is None or draft.current_revision_id != request.get(
                "base_revision"
            ):
                return "The draft changed; recovery cannot overwrite it."
        for month, pin in saved.items():
            if not MonthlyUpdateDraft.objects.filter(
                organization_id=run.organization_id,
                month=month,
                current_revision_id=pin["revision_id"],
            ).exists():
                return "The saved draft changed; recovery cannot overwrite it."
    return None


def claim_execution(run, *, owner, resume=False):
    """Advance an execution token under the caller's run-row transaction lock."""
    require_worker_ownership(run)
    if not isinstance(owner, str) or not owner.strip() or len(owner) > 200:
        raise ValidationError({"owner": "A worker identity is required."})
    refusal = resume_refusal(run, resume=resume)
    if refusal:
        raise RevisionConflict(refusal)
    stopped = run.status in {"failed", "blocked"}
    result = dict(run.result or {})
    previous = result.get("_pulse_execution") or {}
    token = int(previous.get("token", 0)) + 1
    result["_pulse_execution"] = {
        "token": token,
        "owner": owner,
        "claimed_at": timezone.now().isoformat(),
    }
    meta = dict(result.get("_valley_meta") or {})
    if resume:
        automatic = owner == "dead-letter-recovery"
        count = int(meta.get("automatic_recovery_count", 0))
        if automatic and count >= 5:
            raise RevisionConflict(
                "Automatic recovery reached its limit. Review this saved run before resuming."
            )
        if automatic:
            meta["automatic_recovery_count"] = count + 1
        meta["dead_letters"] = [
            {**item, "resolved": True} for item in meta.get("dead_letters", [])
        ]
        meta.update(
            retry_count=0, last_error="", lease_owner=None, lease_expires_at=None
        )
        if stopped:
            run.status, run.error, run.resume_available = "queued", "", False
            # Valley's parallel collection uses per-source counters instead of
            # the general counter above. Reset only the step being resumed.
            for key, retries in list(result.items()):
                if (key.endswith("_step_retries") and isinstance(retries, dict)
                        and run.current_step in retries):
                    result[key] = {step: count for step, count in retries.items() if step != run.current_step}
            failure = result.get("failure")
            # A resumed run has not failed: drop the reason, including a worker-reported kind.
            if isinstance(failure, dict) and (failure.get("code") in {PULSE_STRUCTURED_OUTPUT_ERROR, PULSE_CHECKPOINT_SIZE_ERROR}
                                              or "kind" in failure):
                result.pop("failure")
        result.pop("source_preflight", None)
        # Existing completed collection and pinned evidence remain authoritative.
        run.run_request = {**(run.run_request or {}), "source_preflight_version": 1}
    result["_valley_meta"] = meta
    run.result = result
    run.save(
        update_fields=[
            "result",
            "status",
            "error",
            "resume_available",
            "run_request",
            "updated_at",
        ]
    )
    return {"token": token, "run_id": run.run_id, "status": run.status}
