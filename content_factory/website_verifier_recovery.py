"""Validate authenticated native failures and retain a bounded retry on the goal."""

from dataclasses import dataclass

from django.conf import settings

from . import website_goal as goals
from .website_contract import WebsiteAuthorityError

RECEIPT = "hosted_verifier_recovery_v1"
PUBLIC = "verification_recovery"
RESOURCE_FAILURE = "VERIFIER_RESOURCE_EXHAUSTED"
ACCESS_FAILURE = "GITHUB_ACCESS_REQUIRED"
GENERIC_FAILURE = "NATIVE_VERIFICATION_FAILED"
LARGE_MEMORY = "memory_large"
STAGES = frozenset({"admission", "build", "existing_pages", "proof", "recipe", "bounds", "capture", "verification"})
FAILURE_FIELDS = {"schema_version", "code", "stage", "diagnostic_sha256", "candidate_sha256"}


def _digest(value):
    return isinstance(value, str) and goals.DIGEST.fullmatch(value) is not None


def validated_failure(outcome, payload):
    """Use a closed v2 receipt from the service, bound to the reserved source."""
    failure = outcome.get("failure")
    if (outcome.get("status") != "failed" or type(failure) is not dict
            or set(failure) != FAILURE_FIELDS or type(failure["schema_version"]) is not int
            or failure["schema_version"] != 2
            or not isinstance(failure["code"], str)
            or failure["code"] not in {RESOURCE_FAILURE, ACCESS_FAILURE, GENERIC_FAILURE}
            or not isinstance(failure["stage"], str) or failure["stage"] not in STAGES
            or not _digest(failure["candidate_sha256"]) or not _digest(failure["diagnostic_sha256"])
            or failure["candidate_sha256"] != outcome.get("candidate_sha256")
            or outcome.get("source_sha") != payload.get("expected_source_sha")
            or not isinstance(outcome.get("source_sha"), str)
            or not goals.SHA.fullmatch(outcome["source_sha"])
            or outcome.get("run_id") != payload.get("run_id")):
        return None
    expected = payload.get("publishing_inputs_digest")
    if expected and failure["candidate_sha256"] != expected:
        return None
    return dict(failure)


@dataclass(frozen=True)
class Retry:
    parent_run_id: str
    resource_class: str | None


def _scope(payload):
    return {"source_sha": payload.get("expected_source_sha"), "candidate_sha256": payload.get("publishing_inputs_digest")}


def _matches(saved, payload):
    return saved and saved.get("scope") == _scope(payload)


def dispatch_retry(op, payload):
    """Derive the same successor ID after a timeout or controller restart."""
    saved = goals.mapping(op.receipt.get(RECEIPT))
    if not saved or not saved.get("retry_of"):
        return None
    if not _matches(saved, payload):
        raise WebsiteAuthorityError("website_source_changed", "The saved verification candidate changed. Check the current website source.")
    resource = saved.get("resource_class")
    if resource == LARGE_MEMORY and not getattr(settings, "ARTICLES_HOSTED_VERIFIER_MEMORY_LARGE_ENABLED", False):
        raise WebsiteAuthorityError("worker_unavailable", "Waiting for the configured verifier capacity.", retryable=True)
    return Retry(parent_run_id=saved["retry_of"], resource_class=resource)


def _leave_failed_verifier(op):
    for key in ("hosted_verification_run_id", "failure", "failure_occurrence_id", "failure_fingerprint",
                "failure_class", "channel_options", "transient_started_at"):
        op.receipt.pop(key, None)


def receive_failure(op, payload, failure):
    """Classify the exact terminal job. Return pending, or raise its safe stop."""
    saved = goals.mapping(op.receipt.get(RECEIPT))
    if not _matches(saved, payload):
        saved = {"scope": _scope(payload)}
    failed_id = payload["run_id"]
    sealed = _digest(payload.get("publishing_inputs_digest"))
    code, stage = failure["code"], failure["stage"]
    support = failure["diagnostic_sha256"][:12]
    projection = {"stage": stage, "support_reference": support}

    if code == GENERIC_FAILURE:
        op.receipt[PUBLIC] = {**projection, "state": "needs_attention"}
        return None

    if code == RESOURCE_FAILURE and sealed and not saved.get("memory_attempted") and getattr(
            settings, "ARTICLES_HOSTED_VERIFIER_MEMORY_LARGE_ENABLED", False):
        op.receipt[RECEIPT] = {**saved, "memory_attempted": True, "retry_of": failed_id, "resource_class": LARGE_MEMORY}
        op.receipt[PUBLIC] = {**projection, "state": "verifying"}
        _leave_failed_verifier(op)
        op.receipt["message"] = "Checking the same website build on a verifier with more memory."
        return {"status": "pending"}

    if code == ACCESS_FAILURE and sealed and not saved.get("access_attempted"):
        op.receipt[RECEIPT] = {**saved, "access_wait": failed_id}
        op.receipt[PUBLIC] = {**projection, "state": "awaiting_github"}
        _leave_failed_verifier(op)
        error = WebsiteAuthorityError(ACCESS_FAILURE, "Authorize GitHub access for this repository to continue its saved verification.")
        error.user_action = {"id": "authorize_github", "label": "Authorize GitHub"}
        raise error

    # Generic v2 diagnostics and exhausted typed retries preserve the last receipt
    # and offer no command which would create a new setup or spend from scratch.
    op.receipt[RECEIPT] = {**saved, "stopped": failed_id}
    op.receipt[PUBLIC] = {**projection, "state": "needs_attention"}
    message = ("The verification ran out of memory. Contact support with the reference for this saved build."
        if code == RESOURCE_FAILURE else
        "The saved GitHub authorization could not be verified. Contact support with the reference for this build.")
    error = WebsiteAuthorityError(GENERIC_FAILURE, message)
    error.hosted_verification_halted = True
    error.hosted_verification_message = message
    raise error


def resume_access(op, *, user):
    """Reserve one recheck from the explicit owner action under the goal lock."""
    saved = goals.mapping(op.receipt.get(RECEIPT))
    failed = saved.get("access_wait")
    if not failed or saved.get("access_attempted"):
        return False
    if str(op.payload.get("requested_by_user_id") or "") != str(user.pk):
        raise WebsiteAuthorityError("website_operation_changed", "The founder who requested this setup must recheck GitHub access.")
    op.receipt[RECEIPT] = {**saved, "access_wait": None, "access_attempted": True, "retry_of": failed}
    projection = goals.mapping(op.receipt.get(PUBLIC))
    op.receipt[PUBLIC] = {**projection, "state": "verifying"}
    _leave_failed_verifier(op)
    return True


def clear_diagnostic(op):
    op.receipt.pop(PUBLIC, None)


def halted(receipt):
    return bool(goals.mapping(receipt.get(RECEIPT)).get("stopped"))


def discard_for_new_candidate(op):
    clear_diagnostic(op)
    op.receipt.pop(RECEIPT, None)
