"""Persisted, bounded orchestration of the existing website readiness journey."""
from .website_contract import RunCommandConflict

import logging
import re
from uuid import uuid4
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import quote

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .website_connections import authority_guard, contract_for
from .website_contract import SetupSourceScanRequired, WebsiteAuthorityError, evidence_digest, connection_contract
from .website_journey import journey_for_context
from .website_models import WebsiteConnectionOperation
from .website_failure_classes import failure_class

logger = logging.getLogger(__name__)

RETRY_MINUTES = (1, 2, 5, 10, 20, 40, 60)
DEPLOYMENT_RETRY_MINUTES = (2, 5, 10, 20, 40, 60, 120)
PERMISSION_CODES = frozenset({"github_workflow_permission_required", "github_ci_evidence_permission_required"})
PERMISSION_STEPS = {
    "github_workflow_permission_required": frozenset({"permissions", "setup"}),
    "github_ci_evidence_permission_required": frozenset({"permissions", "verify", "ci-attestation"}),
}

AUTHORIZATION_CODES = frozenset({"github_reconnect_required", "github_authorization_required",
    "github_repository_unavailable", "github_workflow_permission_required", "github_ci_evidence_permission_required",
    "website_connection_required", "website_not_connected", "github_access_required", "github_verification_required"})
DEPLOYMENT_WAIT_CODES = frozenset({"deployment_source_unverified", "deployment_marker_unverified",
    "live_route_unavailable", "ci_attestation_required", "ci_evidence_unavailable", "verified_target_required",
    "deployment_verification_required", "native_ci_attestation_missing", "ci_proof_unavailable"})
# The deployment waits that only the founder's host can end. With
# ARTICLES_READY_ON_MERGE_ENABLED they never stop preparation.
HOST_WAIT_CODES = frozenset({"deployment_source_unverified", "deployment_marker_unverified", "live_route_unavailable",
    "deployment_verification_required", "deployment_route_transient", "deployment_route_unverified",
    "deployment_route_contract_invalid", "deployment_origin_invalid", "deployment_tls_invalid", "deployment_body_oversized"})
SETUP_EXAMPLE_CLEANUP_CODE = "SETUP_EXAMPLE_CLEANUP_REQUIRED"
# Content Factory reported an authorization check it could not complete (a
# timeout while this backend restarted, for example) as this code until it
# split out CONNECTION_SERVICE_TRANSIENT. Such a run is resumed this many times.
UNVERIFIED_AUTHORIZATION_CODE = "CONNECTION_AUTHORIZATION_FAILED"
UNVERIFIED_AUTHORIZATION_RESUMES = 3


def _setup_example_cleanup_action(raw, connection):
    """Accept only CF's exact, portable file/record cleanup instruction."""
    from .website_contract import safe_repository_path
    if not isinstance(raw, dict) or raw.get("id") != "remove_setup_example":
        return None
    path, record = raw.get("file"), raw.get("record")
    if (not isinstance(path, str) or len(path) > 500 or any(ord(char) < 32 or ord(char) == 127 for char in path)
            or not isinstance(record, str) or len(record) > 255
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*(?:/[a-z0-9]+(?:-[a-z0-9]+)*)?", record)):
        return None
    try:
        if safe_repository_path(path) != path:
            return None
    except WebsiteAuthorityError:
        return None
    action = {"id": "remove_setup_example", "label": "Review example cleanup", "file": path, "record": record}
    repository, branch = str(connection.github_repo or ""), str(connection.branch or "")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) and branch and not any(ord(char) < 32 or ord(char) == 127 for char in branch):
        action["url"] = f"https://github.com/{repository}/blob/{quote(branch, safe='')}/{quote(path, safe='/')}"
    return action


def _retain_setup_example_cleanup(op, child):
    """Keep a terminal, current-operation cleanup child waiting for its owner."""
    from .website_operations import validate_operation
    connection = op.connection
    if child.workflow != "article_system_setup" or child.status not in {"blocked", "failed"}:
        return False
    result = child.result if isinstance(child.result, dict) else {}
    nested = result.get("article_system_setup")
    nested = nested if isinstance(nested, dict) else {}
    if not any(code == SETUP_EXAMPLE_CLEANUP_CODE for code in (result.get("error_code"), nested.get("error_code"))):
        return False
    if (child.run_id != op.receipt.get("child_run_id") or child.organization_id != connection.organization_id
            or str(child.domain or "").casefold().strip() != connection.organization.domain.casefold().strip()
            or str(child.github_repo or "").casefold() != connection.github_repo.casefold() or op.generation != connection.generation):
        return False
    action = next((valid for entry in (result.get("user_action"), result.get("requested_action"),
        nested.get("user_action"), nested.get("requested_action")) if (valid := _setup_example_cleanup_action(entry, connection))), None)
    if action is None:
        return False
    saved = child.run_request if isinstance(child.run_request, dict) else {}
    try:
        original, expected = connection_contract(saved), connection_contract(contract_for(connection))
        if any(original.get(key) != expected.get(key) for key in ("website_connection_id", "connection_generation", "repository_id")):
            return False
        if any(key not in saved for key in ("operation_id", "operation_attempt", "deletion_epoch")):
            return False
        operation = validate_operation(connection, {**saved, "run_id": child.run_id})
        if operation is None or operation.action != "workflow":
            return False
    except WebsiteAuthorityError:
        return False
    op.state, op.next_attempt_at = "needs_user", None
    op.receipt = {**op.receipt, "status": "needs_you", "current_step": "setup", "blocked_step": "setup",
        "reason_code": SETUP_EXAMPLE_CLEANUP_CODE, "retryable": False, "user_action": action,
        "message": f"Remove setup example record '{action['record']}' from {action['file']}. Then check again after cleaning it up."}
    return True


def _cleanup_retry_journey(op, context, config, journey):
    """Refresh source facts before dispatching the owner's new cleanup attempt."""
    if (op.payload.get("manual_setup_example_cleanup_retry") or op.payload.get("source_reverify")) and not op.receipt.get("scan_run_id"):
        from .vibe_marketing_views import _article_capabilities_for_context
        capabilities = _article_capabilities_for_context(context, config, force=True)
        return journey_for_context(context, config, capabilities=capabilities)
    return journey


# Content Factory refuses setup when the repository head moved since the scan
# (upper case); the backend's own head check raises the lower-case code
# (website_connections.verify_repository_head). Both restart from a fresh scan.
SOURCE_CHANGED_CODES = frozenset({"SOURCE_CHANGED", "WEBSITE_SOURCE_CHANGED", "website_source_changed"})
# Automatic re-pins to the current head before a moved source becomes a stop
# with "Try again" (which restarts from a fresh scan again). A push storm that
# outruns this many re-reads also has its own source checks queued per push.
SOURCE_REPIN_LIMIT = 3
SOURCE_REPIN_MINUTES = (1, 5, 15)
# Child run states after which a re-pin cannot leave two setups running.
SETTLED_CHILD_STATUSES = frozenset({"completed", "failed", "blocked", "cancelled", "denied"})


SETUP_PR_RESULT_KEYS = ("pr_url", "pull_request_url", "draft_pr_url", "pr_number", "pull_request_number", "draft_pr_number")


def _superseded_setup_binding(op, child):
    """The replaced setup's own original identity, or None when its branch must stay.

    Only a blocked or failed setup of this connection generation that never
    recorded a pull request qualifies. Content Factory repeats these checks
    against its own ledger and GitHub before it removes anything.
    """
    from .website_operations import OPERATION_FIELDS, deletion_epoch
    connection = op.connection
    if child.workflow != "article_system_setup" or child.status not in {"blocked", "failed"}:
        return None
    if str(child.github_repo or "").casefold() != connection.github_repo.casefold():
        return None
    result = child.result if isinstance(child.result, dict) else {}
    nested = result.get("article_system_setup") if isinstance(result.get("article_system_setup"), dict) else {}
    if any(payload.get(key) for payload in (result, nested) for key in SETUP_PR_RESULT_KEYS):
        return None
    saved = child.run_request if isinstance(child.run_request, dict) else {}
    try:
        original, expected = connection_contract(saved), connection_contract(contract_for(connection))
    except WebsiteAuthorityError:
        return None
    if (any(original.get(key) != expected.get(key) for key in ("website_connection_id", "connection_generation", "repository_id"))
            or any(saved.get(key) in (None, "") for key in OPERATION_FIELDS)
            or str(saved["deletion_epoch"]) != str(deletion_epoch(connection))):
        return None
    return {**original, **{key: saved[key] for key in OPERATION_FIELDS}, "run_id": child.run_id,
        "domain": connection.organization.domain, "github_repo": connection.github_repo}


def _queue_superseded_setup_cleanup(op, child):
    """Record the replaced setup's branch cleanup; the reconciler contacts the worker."""
    binding = _superseded_setup_binding(op, child)
    if binding is None:
        return None
    connection = op.connection
    followup, _ = WebsiteConnectionOperation.objects.get_or_create(
        idempotency_key=f"{connection.pk}:superseded-setup:{child.run_id}", defaults={
            "connection": connection, "generation": connection.generation, "action": "superseded-setup-cleanup",
            "payload": {"run_id": child.run_id, "binding": binding, "prepare_operation_id": str(op.pk),
                "superseded_attempt": op.payload.get("attempt", 1)},
            "receipt": {"status": "queued", "run_id": child.run_id, "repository_modified": None}})
    return followup


def _end_recovery_claims(op):
    """Close staff recovery claims on a preparation the founder stopped."""
    from .staff_setup_recovery import CLAIM as STAFF_CLAIM
    from .staff_verified_setup_recovery import CLAIM as VERIFIED_CLAIM
    ended_at = timezone.now().isoformat()
    for key in (STAFF_CLAIM, VERIFIED_CLAIM):
        claim = op.receipt.get(key)
        if isinstance(claim, dict):
            op.receipt[key] = {**claim, "state": "ended_by_owner_stop", "previous_state": claim.get("state"),
                "ended_at": ended_at}


def _cancel_prepare_child(op, config):
    """Fence a stalled child through the ordinary durable cancellation control.

    A blocked or failed setup child has already stopped. The new attempt
    replaces it, so its own review branch is queued for cleanup instead.
    """
    from workflow_runs.models import ContentFactoryRun
    from .website_operations import cancel_operation, deletion_epoch
    identifiers = list(dict.fromkeys(identifier for identifier in (op.receipt.get("hosted_verification_run_id"), op.receipt.get("child_run_id") or op.payload.get("run_id")) if identifier))
    for child_id in identifiers:
        child = ContentFactoryRun.objects.filter(run_id=child_id, organization_id=op.connection.organization_id).first()
        if child is not None and child.status in {"failed", "blocked"}:
            _queue_superseded_setup_cleanup(op, child)
        if child is None or child.status in {"completed", "failed", "blocked", "cancelled", "denied"}:
            continue
        from .website_run_authority import execution_request
        saved = execution_request(child)
        cancel_operation(config, data={**contract_for(op.connection), "operation_id": saved.get("operation_id"),
            "operation_attempt": saved.get("operation_attempt", 1), "deletion_epoch": deletion_epoch(op.connection)},
            idempotency_key=f"prepare-retry:{op.pk}:{op.payload.get('attempt', 1)}:{child_id}")


def _checking_owner_wait(op):
    """A permission, review, merge or deploy recheck preserves its saved child."""
    if op.state != "needs_user" or op.receipt.get("failure_class") in {"repairable", "strategy", "unsupported"}:
        return False
    action = op.receipt.get("user_action") or {}
    action_id = action.get("id") if isinstance(action, dict) else None
    if action_id in {"merge_pr", "review_setup", "review_github_permissions", "authorize_github",
            "deploy_site", "choose_articles_page"}:
        return True
    # Older receipts can lack the action object. Do not let an explicit retry or
    # failed-run action inherit this compatibility treatment from its step name.
    return action_id is None and op.receipt.get("current_step") in {"merge", "permissions", "verify", "ci-attestation"}


def _carry_reset_scan(current, op, preview, *, company_id, user):
    """Use the reset's own completed scan only for a choice on that exact source."""
    if not preview or getattr(getattr(current, "_state", None), "adding", None) is not False:
        return op
    reset = current.operations.filter(action="reset", generation=current.generation,
        state__in=["review_required", "rechecking"], payload__recheck=True,
        payload__company_id=str(company_id), payload__requested_by_user_id=str(user.pk)).first()
    scan_id = reset.receipt.get("scan_run_id") if reset else None
    if scan_id and current.scan_snapshots.filter(generation=current.generation, run_id=scan_id,
            source_sha=preview["source_sha"]).exclude(detector_version="github_head").exists():
        op.receipt = {**op.receipt, "scan_run_id": scan_id}
        op.save(update_fields=["receipt"])
    return op


def start_prepare(config, *, expected=None, company_id=None, user=None, retry=False, target="ready", force_successor=False, consent=None, reviewed_reset_id=None):
    """Reuse one prepare receipt for the current consent generation."""
    connection = config.website_connection
    if connection is None:
        from .website_connection_codes import not_connected
        raise not_connected("Select and authorize your website repository first.")
    from website_adapter import leave_alone
    leave_alone(connection)
    # A new-journey setup never merges without the owner's click, and that
    # stays true even if V2 is later switched off (G10).
    from .website_setup_owner_approval import require_owner_click
    require_owner_click(getattr(connection, "organization", None))
    binding = {**(contract_for(connection) if expected is None else expected)}
    if getattr(connection, "organization", None):
        binding.update(domain=connection.organization.domain, github_repo=connection.github_repo)
    with authority_guard(binding, action="read") as current:
        from .website_lifecycle import guard_removal
        guard_removal(current)
        # Legacy prepare and deploy-site actions carry no operation binding.
        # Never downgrade an incomplete attempt-bound request into either.
        if "operation_id" in binding or "operation_attempt" in binding:
            from .website_setup_restart import guard_owner_retry
            guard_owner_retry(current, binding, company_id=company_id, user=user)
        if getattr(getattr(current, "_state", None), "adding", None) is False:
            from .website_lifecycle import ACTIVE_RESET
            reset = current.operations.filter(action="reset", generation=current.generation, state__in=ACTIVE_RESET)
            if reviewed_reset_id:
                if not reset.filter(pk=reviewed_reset_id, state="rechecking", payload__recheck=True).exists():
                    raise WebsiteAuthorityError("website_operation_changed", "Open your current website check.")
            elif reset.exists():
                raise WebsiteAuthorityError("website_operation_changed", "Wait for your website check to finish.")
        from .website_goal import enrolled
        from django.conf import settings
        preview = None
        if "article_preview" in binding:
            from .website_article_preview import reserve_selection
            preview = reserve_selection(current, binding, target, consent)
            latest = current.operations.select_for_update().filter(generation=current.generation,
                action="prepare").order_by("-created_at", "-pk").first()
            if latest is not None:
                # A duplicate click, including a lost response, is a read of the
                # same job. A different choice cannot displace existing work.
                if (latest.payload.get("article_preview") == preview
                        and str(latest.payload.get("company_id")) == str(company_id)):
                    return latest
                raise WebsiteAuthorityError("website_operation_changed", "Open your saved setup to continue.")
        if target != "ready" and not (target == "first_article_live" and enrolled(current.organization_id)
            and getattr(settings, "ARTICLES_FIRST_ARTICLE_GOAL_ENABLED", False)
            and getattr(settings, "ARTICLES_SETUP_CONSENT_ENABLED", False)):
            raise WebsiteAuthorityError("website_prepare_blocked", "Only the ready goal is available until first-article publication is enabled.", status=422)
        if enrolled(current.organization_id):
            from .website_goal_runner import start_goal
            goal_op = start_goal(current, company_id=company_id, user=user, retry=retry, target=target,
                now=timezone.now(), force_successor=force_successor, consent=consent, **({"preview": preview} if preview else {}))
            return _carry_reset_scan(current, goal_op, preview, company_id=company_id, user=user)
        if hasattr(current, "operations"):
            from .website_goal_runner import owns_goal
            reserved = WebsiteConnectionOperation.objects.filter(connection_id=current.pk, generation=current.generation, action="prepare",
                receipt__has_key="goal").order_by("-created_at", "-pk").first()
            if reserved and owns_goal(reserved):
                raise WebsiteAuthorityError("website_prepare_blocked", "Goal execution is disabled; reserved work is retained instead of redispatched.")
        op, created = WebsiteConnectionOperation.objects.get_or_create(
            idempotency_key=f"{current.pk}:prepare:{current.generation}", defaults={
                "connection": current, "generation": current.generation, "action": "prepare",
                "payload": {"company_id": str(company_id or ""), "requested_by_user_id": str(getattr(user, "pk", "") or ""), "attempt": 1, "user_clicks": 1,
                    **({"article_preview": preview} if preview else {})},
                "receipt": {"status": "working", "current_step": "verify-access", "message": "Preparing your website for articles."}})
        if op.action != "prepare" or op.generation != current.generation:
            raise WebsiteAuthorityError("operation_key_conflict", "The saved preparation belongs to another website.")
        from .staff_setup_recovery import retains_child
        from .staff_verified_setup_recovery import holds
        if not created and (retains_child(op) or holds(op)):
            if not (retry and op.state == "cancelled"):
                return op
            # The founder stopped this preparation, which ends any staff
            # recovery of its child. Without this, Prepare returned the stopped
            # receipt unchanged forever (MLAI, 8 Dec 2026).
            _end_recovery_claims(op)
        if not created and retry:
            from .website_prepare_setup_cap import handle_held_restart
            if handle_held_restart(op, connection=current):
                return op
            from .website_run_authority import owned_goal_child, wait_for_execution
            owned_child = owned_goal_child(op, include_completed=False)
            if owned_child is not None:
                wait_for_execution(op, owned_child, now=timezone.now())
                op.save(update_fields=["state", "next_attempt_at", "receipt", "updated_at"])
                return op
        if not created and retry and op.state in {"needs_attention", "needs_user", "cancelled", "stopped"}:
            cleanup_retry = (op.state == "needs_user" and op.receipt.get("reason_code") == SETUP_EXAMPLE_CLEANUP_CODE
                and _setup_example_cleanup_action(op.receipt.get("user_action"), current) is not None)
            check_again = _checking_owner_wait(op)
            # The setup refused a scan of an older repository head. Retrying with
            # that scan id replays the same refusal, so start again from a scan
            # of the current head (Pawshare, 6 Nov 2026).
            source_changed = op.receipt.get("reason_code") in SOURCE_CHANGED_CODES
            if not check_again:
                _cancel_prepare_child(op, config)
            op.state, op.next_attempt_at = "pending", None
            op.receipt = {**op.receipt, "step_failures": {}, "status": "working", "user_action": None, "last_completed": None,
                "child_run_id": op.receipt.get("child_run_id") if check_again else None,
                "reason_code": "", "blocked_step": None, "deployment_attempts": 0,
                "dispatch_outcome": "replayed" if check_again else "new_attempt"}
            for key in ("deployment_wait_started_at", "transient_started_at", "child_resume_pending", "failure_class",
                    "source_repins", "child_dispatch_budget"):
                # A scan-budget hold is judged again at the next scan (plan B3).
                op.receipt.pop(key, None)
            op.payload = {**op.payload, "attempt": op.payload.get("attempt", 1) + (0 if check_again else 1),
                "user_clicks": op.payload.get("user_clicks", 1) + 1}
            if not check_again:
                op.payload["retry_epoch"] = uuid4().hex
                op.payload.pop("run_id", None)
                op.payload["repair_setup"] = True
            if cleanup_retry:
                op.payload["manual_setup_example_cleanup_retry"] = True
            if source_changed and not check_again:
                op.payload["source_reverify"] = True
                op.receipt["current_step"] = "scan"
            if cleanup_retry or (source_changed and not check_again):
                for key in ("scan_run_id", "setup_run_id", "completed_steps"):
                    op.receipt.pop(key, None)
            op.save(update_fields=["state", "next_attempt_at", "receipt", "payload", "updated_at"])
        elif not created and retry and op.state == "completed" and _readiness_lapsed(config, current):
            # "Check website again" on a finished preparation whose proof has
            # lapsed: re-verify on the server, as a source change would, rather
            # than replaying a completion the website no longer satisfies.
            for field, value in _source_recheck_values(op, message="Checking your website again.").items():
                setattr(op, field, value)
            op.payload["user_clicks"] = op.payload.get("user_clicks", 1) + 1
            op.receipt["dispatch_outcome"] = "new_attempt"
            op.save(update_fields=["state", "next_attempt_at", "receipt", "payload", "updated_at"])
            _adopt_source_checks(current, op)
        elif not created:
            op.receipt = {**op.receipt, "dispatch_outcome": "replayed"}
            # A response replay must not invalidate a worker's updated_at lease.
            op.save(update_fields=["receipt"])
        if created:
            _carry_reset_scan(current, op, preview, company_id=company_id, user=user)
    return op


def _claim_prepare(identifier, now):
    from .staff_setup_recovery import followable
    from .staff_verified_setup_recovery import followable as follow_verified_recovery
    with transaction.atomic():
        op = WebsiteConnectionOperation.objects.select_for_update().select_related("connection__organization").filter(
            followable() | follow_verified_recovery() | Q(state__in=["pending", "running"]) | Q(state="needs_user", receipt__user_action__id__in=["deploy_site","merge_pr","review_draft"]),
            pk=getattr(identifier, "pk", identifier), action="prepare").first()
        if op is None or op.next_attempt_at and op.next_attempt_at > now:
            return None
        from .website_goal_runner import owns_goal
        from .website_goal import enrolled
        if owns_goal(op) and not enrolled(op.connection.organization_id):
            return None
        if op.generation != op.connection.generation or op.connection.state != "connected":
            op.state = "cancelled"
            op.receipt = {**op.receipt, "status": "authority_changed", "message": "Website access changed."}
            op.save(update_fields=["state", "receipt", "updated_at"])
            return None
        op.state, op.attempts = "running", op.attempts + 1
        op.next_attempt_at = now + timedelta(minutes=5)
        op.save(update_fields=["state", "attempts", "next_attempt_at", "updated_at"])
        op._claimed_at = op.updated_at
        if owns_goal(op):
            from .website_goal import mapping as goal_mapping
            op._claimed_goal_revision = goal_mapping(op.receipt.get("goal")).get("revision")
        return op


def _prepare_context(op):
    from django.contrib.auth import get_user_model
    from .vibe_marketing_views import get_founder_company_context, _get_config
    user = get_user_model().objects.get(pk=op.payload["requested_by_user_id"], is_active=True)
    context = get_founder_company_context(user, company_id=op.payload["company_id"])
    if context.organization.pk != op.connection.organization_id:
        raise WebsiteAuthorityError("website_connection_changed", "This website belongs to another company.")
    config = _get_config(context.organization)
    if config.website_connection_id != op.connection_id:
        raise WebsiteAuthorityError("website_connection_changed", "The selected website changed.")
    return context, config, user


def _persist_prepare(op, *, now):
    from .website_notification_outbox import enabled,track_transition,reserve_notice
    from .website_goal_runner import owns_goal
    from .website_first_article_billing import REFUND_TERMINAL
    from .website_first_article_refunds import reserve_refund
    from .website_cost_recovery import pending_for, lock_connection, reserve as reserve_usage_refresh
    from .website_operational_alerts import budget_alert, stall_alert
    from .website_operational_alert_delivery import reserve as reserve_operational_alert
    notify = enabled(op.connection) and owns_goal(op)
    try:
        from .founder_transitions import owns_notifications
    except (ImportError, AttributeError):
        owns_notifications = None
    if owns_notifications is not None and owns_notifications(getattr(op.connection, "organization", None)):
        notify = False
    refund = op.state in REFUND_TERMINAL and bool(op.receipt.get("first_article_billing"))
    accounting = bool(pending_for(op))
    incidents = [item for item in (budget_alert(op, now=now), stall_alert(op, now=now)) if item is not None]
    if notify or refund or accounting or incidents:
        with transaction.atomic():
            if (accounting or incidents) and not lock_connection(op):
                return None
            notice=track_transition(op,now=now) if notify else None
            saved=_persist_prepare_state(op,now=now)
            if saved is not None:
                if refund:reserve_refund(op,now=now)
                if notify:reserve_notice(op,notice,now=now)
                if accounting:reserve_usage_refresh(op,now=now)
                for incident in incidents:reserve_operational_alert(op,incident,now=now)
            return saved
    return _persist_prepare_state(op,now=now)


def _persist_prepare_state(op, *, now):
    # Registry-derived actions on prepare receipts retain today's wire ids
    # until the canonical-id rollout; legacy/P2-off receipts stay identical.
    from .p2_foundation import policy_v2_applies
    if policy_v2_applies(getattr(op.connection, "organization", None)):
        from .registry_policy import effective_entry, wire_action_id
        code = op.receipt.get("reason_code") or op.receipt.get("error_code")
        entry = effective_entry(code, op.connection.organization)
        action = op.receipt.get("user_action")
        if entry and isinstance(action, dict) and entry.get("action_id"):
            op.receipt = {**op.receipt, "user_action": {**action, "id": wire_action_id(entry["action_id"])}}
    from .website_goal_audit import enabled, preserve_during_prepare_write
    if enabled(op.connection.organization_id):
        return preserve_during_prepare_write(op, lambda: _persist_prepare_claim(op, now=now))
    return _persist_prepare_claim(op, now=now)


def _persist_prepare_claim(op, *, now):
    # Compare the lease and generation after remote work. A disconnect always wins.
    query = WebsiteConnectionOperation.objects.filter(pk=op.pk, action="prepare", state="running", attempts=op.attempts,
        updated_at=op._claimed_at, connection__generation=op.generation, connection__state="connected")
    from .website_goal_runner import owns_goal
    if owns_goal(op):
        query = query.filter(receipt__goal__revision=op._claimed_goal_revision,
            connection__configuration_version=op.connection.configuration_version)
    fields = dict(state=op.state, receipt=op.receipt, payload=op.payload, next_attempt_at=op.next_attempt_at, updated_at=now)
    if op.state == "needs_attention" and op.receipt.get("status") in ("staff_fixing", "handoff_prepared"):
        # Only the winning setup lease can reserve a private repair escalation.
        from .article_roo_alerts import reserve_setup
        with transaction.atomic():
            changed = query.update(**fields)
            if changed == 1:
                reserve_setup(op)
    else:
        changed = query.update(**fields)
    if owns_goal(op) and changed != 1:
        return None
    if changed == 1 and op.state in ("needs_attention", "stopped"):
        from .article_recovery import enabled as recovery_enabled
        if recovery_enabled(getattr(op.connection, "organization_id", None)):
            from .article_recovery_metrics import observe_stop
            transaction.on_commit(lambda pk=op.pk: observe_stop(pk), robust=True)
    return op


def _finish_prepare(op, *, now):
    from .website_goal_runner import owns_goal, finish_goal
    if owns_goal(op):
        finish_goal(op, now=now)
    from . import website_prepare_counters as counters
    from . import website_prepare_sticky_stop as sticky
    counters.observe(op)
    sticky.record_stop(op, now=now)
    if op.state == "completed":
        # The operation's scan budget bounds a loop that never finishes; a
        # website that reached Ready starts it again (plan B3).
        sticky.reset_scan_budget(op)
        # B25: a staff fix that reached Ready ends its bounded life as Ready.
        from .website_staff_fixing import active as staff_fixing_active, close as close_staff_fixing
        if staff_fixing_active(op):
            close_staff_fixing(op, "ready", now=now)
    if op.state not in {"pending", "running"} and op.receipt.get("staff_alerted"):
        # Ready, or stopped, cancelled or superseded: this preparation's own
        # deadline alert is no longer a founder waiting on it.
        from .website_live_status import close_prepare_alert
        close_prepare_alert(op)
    logger.info("website_prepare operation=%s company=%s connection=%s generation=%s step=%s state=%s reason=%s attempt=%s next_attempt=%s dispatch_outcome=%s",
        op.pk, op.payload.get("company_id"), op.connection_id, op.generation, op.receipt.get("current_step"),
        op.state, op.receipt.get("reason_code", ""), op.attempts, op.next_attempt_at, op.receipt.get("dispatch_outcome", ""))
    saved = _persist_prepare(op, now=now)
    if saved is not None and saved.state not in {"pending", "running"}:
        from .website_readiness import shadow_for_operation as readiness_shadow_for_operation
        readiness_shadow_for_operation(saved, "setup_completed", state=saved.state)
    if saved is not None and saved.state == "needs_attention" and counters.at_cap(saved.receipt):
        # The same failure stopped OWNER_RETRY_CAP times: Try again is no
        # longer offered, so staff hear of it now (the sweep's own slot).
        try:
            from .founder_stuck_alerts import queue_operation_stopped_alert
            queue_operation_stopped_alert(saved, code=str(saved.receipt.get("reason_code") or ""), now=now)
        except Exception:  # noqa: BLE001 - the stuck sweep queues the same alert later
            logger.exception("website_prepare retry_cap_alert_failed operation=%s", saved.pk)
    return saved


def _permission_action(connection, *, grants=None):
    from .website_github_permissions import installation_grants
    grants = grants or installation_grants(connection)
    return {"id": "review_github_permissions", "label": "Review GitHub permissions", "url": grants["settingsUrl"]}


def prepare_failure(op, step, error, *, now=None):
    """Classify failures without asking the founder to repeat retryable work."""
    from .website_failure_scope import taxonomy_enabled
    from .website_failure_contract import resolve_failure
    now = now or timezone.now()
    if getattr(error, "hosted_verification_halted", False):
        from .website_prepare_counters import count_failure
        count_failure(op)
        op.state, op.next_attempt_at = "needs_attention", None
        for key in ("failure", "failure_occurrence_id", "failure_fingerprint", "channel_options"):
            op.receipt.pop(key, None)
        op.receipt.update(status="needs_attention", failure_class="unsupported", reason_code="NATIVE_VERIFICATION_FAILED",
            message=error.hosted_verification_message, user_action=None, retryable=False)
        return
    code = getattr(error, "code", "website_prepare_unavailable")
    message = str(error) or "Website preparation is temporarily unavailable."
    failures = dict(op.receipt.get("step_failures") or {})
    step = str(step or op.receipt.get("current_step") or "prepare")
    policy_enabled = taxonomy_enabled(op.connection.organization_id)
    observation_enabled = taxonomy_enabled(op.connection.organization_id, observe=True)
    decision = resolve_failure(getattr(error, "causal_code", code) if observation_enabled or policy_enabled else code, getattr(error, "result", None),
        retryable=getattr(error, "retryable", False), status=getattr(error, "status", None),
        stage=step, action=getattr(error, "user_action", None), findings=getattr(error, "findings", None),
        apply=policy_enabled, observe=observation_enabled, local=getattr(error, "result", None) is None)
    if observation_enabled and not policy_enabled and getattr(error, "result", None) is None and getattr(error, "legacy_projection", None):
        from .website_failure_classes import legacy_failure_class
        original = error.legacy_projection
        decision = {**decision, "code": original["code"], "failure_class": legacy_failure_class(original["code"],
            retryable=original["retryable"], status=getattr(error, "status", None))}
    code, classification = decision["code"], decision["failure_class"]
    from . import website_prepare_counters as counters
    counters.count_failure(op)
    strict_policy = bool(policy_enabled or decision["contract_invalid"])
    permission_needed = step in PERMISSION_STEPS.get(code, ())
    if not (strict_policy and classification == "waiting"):
        failures[step] = failures.get(step, 0) + 1
    if strict_policy and decision["failure"] is not None and not (
            code == "GITHUB_ACCESS_REQUIRED" and (op.receipt.get("verification_recovery") or {}).get("state") == "awaiting_github"):
        message = decision["failure"]["user_message"]
    op.receipt = {**op.receipt, "step_failures": failures, "reason_code": code, "message": message,
        "failure_class": classification, "retryable": classification == "transient"}
    # Only the stop being recorded now may offer another channel (the
    # unsupported branch below sets it again); an earlier stop's offer would
    # turn a repairable, owner-retryable stop into "can't be done yet".
    op.receipt.pop("channel_options", None)
    if decision["failure"] is not None and (strict_policy or decision["versioned"]):
        op.receipt["failure"] = decision["failure"]
        op.receipt["failure_fingerprint"] = decision["failure"]["failure_fingerprint"]
        op.receipt["failure_taxonomy_policy_applied"] = strict_policy
        # A pushed/pulled observation retains the producer's occurrence. Local
        # preparation outcomes bind to the existing lease/attempt, not delivery
        # IDs or a fabricated site goal. B2/B4 still own goal-wide counters.
        from uuid import UUID, NAMESPACE_URL, uuid5
        source = getattr(error, "result", None) or {}
        nested = source.get("article_system_setup") if isinstance(source, dict) else {}
        nested = nested if isinstance(nested, dict) else {}
        occurrence = source.get("failure_occurrence_id") or nested.get("failure_occurrence_id")
        if isinstance(occurrence, str):
            try:
                UUID(occurrence)
            except ValueError:
                occurrence = None
        else:
            occurrence = None
        if not occurrence:
            occurrence = str(uuid5(NAMESPACE_URL, f"mlai:prepare-failure:v1:{op.pk}:{op.generation}:{op.payload.get('attempt', 1)}:{op.attempts}:{step}"))
        op.receipt["failure_occurrence_id"] = occurrence
        from . import website_strategy as goal_strategy
        if "goal" in op.receipt and goal_strategy.enabled() and isinstance(source, dict) and "strategy_exhausted" in source:
            op.receipt["strategy_observation_invalid"] = not goal_strategy.valid_exhaustion(op.receipt["goal"], source["strategy_exhausted"])
    if observation_enabled:
        op.receipt["failure_taxonomy_observation"] = {"failure": decision["failure"], "classification": decision["failure"]["failure_class"] if decision["failure"] else None,
            "policy_classification": classification, "contract_invalid": decision["contract_invalid"]}
    # The page choice is an ask whatever the registry's policy view says: the
    # error is raised only when the founder's consent says they choose (or a
    # legacy card renders it), so it never becomes a "Try again" stop (plan A9).
    page_choice = (code == "articles_page_choice_required"
        and (getattr(error, "user_action", None) or {}).get("id") == "choose_articles_page")
    from .website_staff_fixing import enter as enter_staff_fixing, repair_exhausted
    repair = repair_exhausted(getattr(error, "result", None))
    if repair is not None and code not in SOURCE_CHANGED_CODES:
        # B11: the repair loop ran out on our own candidate. Staff fix it; the
        # founder is told nothing is needed. Keyed on the receipt, not the code.
        source = getattr(error, "result", None) or {}
        enter_staff_fixing(op, now=now, code=code, step=step, repair_receipt=repair,
                           run_id=str(source.get("setup_run_id") or source.get("run_id") or ""))
        from .website_operations import prepare_receipt
        op.receipt = prepare_receipt(op)
        return
    if code == "RUN_BUDGET_NOT_CONFIGURED":
        # B14: no dollar ceiling source is our configuration fault. Staff are
        # alerted at once; the founder sees "working" and is never charged.
        _alert_budget_not_configured(op, now=now)
    scan_required = isinstance(error, SetupSourceScanRequired) and step == "setup"
    if (code in SOURCE_CHANGED_CODES or scan_required) and _repin_to_current_source(op, now=now):
        if scan_required and op.state == "pending" and op.receipt.get("current_step") == "scan":
            op.receipt["message"] = "Reading the current website source before preparing your articles page."
    elif scan_required:
        # Goal-owned or exhausted re-scans need an explicit action, never another blind setup attempt.
        op.state, op.next_attempt_at = "needs_user", None
        op.receipt.update(status="needs_you", message=message,
                          user_action={"id": "scan", "label": "Scan current website"})
    elif (getattr(error, "user_action", None) and (classification == "needs_user" or page_choice
            or not strict_policy and getattr(error, "result", None) is None)
            and (code not in PERMISSION_CODES or permission_needed)):
        op.state, op.next_attempt_at = "needs_user", None
        op.receipt.update(status="needs_you", user_action=error.user_action, failure_class="needs_user", retryable=False)
    elif permission_needed and (not strict_policy or classification == "needs_user"):
        op.state, op.next_attempt_at = "needs_user", None
        op.receipt.update(status="needs_you", user_action=_permission_action(op.connection), failure_class="needs_user", retryable=False)
    elif code in AUTHORIZATION_CODES and code not in PERMISSION_CODES and (not strict_policy or classification == "needs_user"):
        op.state = "needs_user"
        op.receipt.update(status="needs_you", user_action={"id": "authorize_github", "label": "Authorize GitHub"},
            failure_class="needs_user", retryable=False)
        op.next_attempt_at = None
    elif strict_policy and classification == "waiting" and code not in DEPLOYMENT_WAIT_CODES:
        from datetime import datetime
        count = op.receipt.get("waiting_observations", 0) + 1
        op.receipt["waiting_observations"] = count
        started = op.receipt.setdefault("waiting_started_at", now.isoformat())
        deadline = datetime.fromisoformat(started) + timedelta(hours=24)
        if now >= deadline:
            from .website_operational_alerts import record_policy_stall
            record_policy_stall(op, step=step, reason="waiting_policy_deadline", started_at=started, deadline=deadline, now=now)
        op.state = "pending" if now < deadline else "needs_attention"
        op.receipt["status"] = "waiting_for_step" if op.state == "pending" else "needs_attention"
        op.next_attempt_at = min(deadline, now + timedelta(minutes=DEPLOYMENT_RETRY_MINUTES[min(count - 1, len(DEPLOYMENT_RETRY_MINUTES) - 1)])) if op.state == "pending" else None
        op.receipt.pop("user_action", None)
    elif (not strict_policy and code in DEPLOYMENT_WAIT_CODES) or classification == "waiting":
        count = op.receipt.get("deployment_attempts", 0) + 1
        op.receipt["deployment_attempts"] = count
        started = op.receipt.setdefault("deployment_wait_started_at", now.isoformat())
        from datetime import datetime
        deadline = datetime.fromisoformat(started) + timedelta(hours=24)
        from .website_deployment import enabled as deploy_detection_enabled, valid as valid_deployment_hint, manual_action
        from .website_goal import mapping
        source = mapping(op.receipt.get("goal")).get("current_source_sha") or getattr(op.connection,"verified_sha",None)
        deployment_hint = mapping(getattr(op.connection,"capabilities",None)).get("deploymentFingerprint")
        manual_deploy = deploy_detection_enabled() and valid_deployment_hint(deployment_hint,op.connection,source) and deployment_hint["automation"] == "manual"
        if manual_deploy:
            deadline = now
        elif now >= deadline:
            from .website_operational_alerts import record_policy_stall
            record_policy_stall(op, step=step, reason="deployment_policy_deadline", started_at=started, deadline=deadline, now=now)
        op.receipt["failure_class"] = "waiting"
        from .website_live_status import enabled as ready_on_merge
        if ready_on_merge() and not manual_deploy and now >= deadline:
            # Past the deadline the wait is a status plus a staff alert, not a
            # stop and not a "deploy your site" ask: a quiet re-check carries on.
            from .website_live_status import raise_staff_alert, prepare_alert_source, HOST_HELP, saved_host, STAFF_TOLD
            raise_staff_alert(op.connection, code=code, now=now, source_sha=prepare_alert_source(op))
            op.state, op.next_attempt_at = "pending", now + timedelta(hours=2)
            op.receipt.pop("user_action", None)
            op.receipt.update(status="waiting_for_deployment", retryable=True, staff_alerted=True,
                message=(HOST_HELP[saved_host(op.connection)] if code in HOST_WAIT_CODES
                    else "We're still checking the latest change to your website.") + STAFF_TOLD)
        else:
            op.state = "pending" if now < deadline else "needs_user"
            op.receipt["status"] = "waiting_for_deployment" if op.state == "pending" else "needs_you"
            op.next_attempt_at = min(deadline, now + timedelta(minutes=DEPLOYMENT_RETRY_MINUTES[min(count - 1, len(DEPLOYMENT_RETRY_MINUTES) - 1)])) if op.state == "pending" else None
            if op.state == "needs_user":
                provider = (getattr(op.connection, "capabilities", {}) or {}).get("hosting_provider") or "your hosting provider"
                op.receipt.update(message=f"Deploy your site with {provider}, then check again.",
                    user_action={"id": "deploy_site", "label": "Deploy your site", "hosting_provider": provider})
                if deploy_detection_enabled():
                    action = manual_action(op.connection,source)
                    op.receipt.update(user_action=action,message=action["instructions"] + " We’ll check the live site and continue when it is deployed.")
                # Keep a quiet observer after the owner prompt, so a manual deploy
                # resumes without requiring another button click.
                op.next_attempt_at = now + timedelta(hours=2)
    elif classification == "transient":
        from datetime import datetime
        started = op.receipt.setdefault("transient_started_at", now.isoformat())
        deadline = datetime.fromisoformat(started) + timedelta(hours=24)
        if now >= deadline:
            from .website_operational_alerts import record_policy_stall
            record_policy_stall(op, step=step, reason="transient_policy_deadline", started_at=started, deadline=deadline, now=now)
        op.state = "pending" if now < deadline else "needs_attention"
        op.next_attempt_at = min(deadline, now + timedelta(minutes=RETRY_MINUTES[min(failures[step] - 1, len(RETRY_MINUTES) - 1)])) if op.state == "pending" else None
        op.receipt["status"] = "working" if op.state == "pending" else "needs_attention"
    elif classification == "needs_user":
        if strict_policy and (code in PERMISSION_CODES or not decision["failure"] or not decision["failure"]["action"]):
            op.state, op.next_attempt_at = "needs_attention", None
            op.receipt.update(status="needs_attention")
            op.receipt.pop("user_action", None)
        else:
            op.state, op.next_attempt_at = "needs_user", None
            op.receipt.update(status="needs_you", user_action=decision["failure"]["action"] if strict_policy else {
                "id": "open_run", "label": "Open setup run", "run_id": op.receipt.get("child_run_id")})
    elif code == "sandbox_session_expired":
        op.state, op.next_attempt_at = "needs_attention", None
        op.receipt.update(status="needs_attention", retryable=False)
        op.receipt.pop("user_action", None)
    elif classification == "unsupported":
        op.next_attempt_at = None
        if strict_policy:
            op.state = "needs_attention"
            op.receipt.update(status="needs_attention")
            op.receipt.pop("user_action", None)
            op.receipt.pop("channel_options", None)
        else:
            op.state = "stopped"
            op.receipt.update(status="stopped", channel_options=["portable"],
                user_action={"id": "choose_article_channel", "label": "Choose an articles channel"})
    else:
        op.state, op.next_attempt_at = "needs_attention", None
        op.receipt.update(status="needs_attention", user_action={"id": "retry", "label": "Try again"})
    from .website_operations import prepare_receipt
    counters.observe(op)
    op.receipt = prepare_receipt(op)


def _alert_budget_not_configured(op, *, now):
    from .founder_journey_alerts import queue_founder_journey_alert
    logger.error("website_prepare_budget_not_configured operation=%s connection=%s", op.pk, op.connection_id)
    try:
        queue_founder_journey_alert(organization=op.connection.organization, alert_reason="our_team_item",
            company_id=op.payload.get("company_id"), slot=f"budget-not-configured-{op.pk}-{op.generation}",
            details={"kind": "run_budget_not_configured", "code": "RUN_BUDGET_NOT_CONFIGURED",
                     "website_operation_id": str(op.pk)})
    except Exception:  # noqa: BLE001 - the log line above still reaches staff
        logger.error("website_prepare_budget_alert_failed operation=%s", op.pk, exc_info=True)


def _repin_to_current_source(op, *, now):
    """Re-read the moved repository head and carry on, instead of stopping (plan A11).

    A setup or check refused because GitHub's branch moved can never pass on
    the old scan, so the preparation starts again from a scan of the current
    head, as "Try again" does: a new attempt and request identity, no replayed
    scan or setup run, and the owner's saved consent and company kept. A
    failed or blocked setup child has its branch queued for cleanup, as a
    retry would. An active child retains its lease and a bounded poll waits
    for settlement before another dispatch. Bounded by ``SOURCE_REPIN_LIMIT``; after that the
    stop stands with "Try again". Goal-owned preparations are left to the goal
    runner, which re-pins them itself on a source change.
    """
    from .website_goal_runner import owns_goal
    if owns_goal(op):
        return False
    count = int(op.receipt.get("source_repins") or 0) + 1
    if count > SOURCE_REPIN_LIMIT:
        return False
    from workflow_runs.models import ContentFactoryRun
    children = [ContentFactoryRun.objects.filter(run_id=identifier, organization_id=op.connection.organization_id).first()
        for identifier in dict.fromkeys(identifier for identifier in (op.receipt.get("hosted_verification_run_id"),
            op.receipt.get("child_run_id") or op.payload.get("run_id")) if identifier)]
    if any(child is not None and child.status not in SETTLED_CHILD_STATUSES for child in children):
        from django.utils.dateparse import parse_datetime
        # An active child still owns its effects. Wait on that same child and
        # re-read the current head only when it has actually settled.
        deadline = parse_datetime(str(op.receipt.get("source_wait_until") or "")) or now + timedelta(minutes=30)
        if now >= deadline:
            from .website_staff_fixing import enter
            enter(op, now=now, code="website_source_changed", step="setup",
                  repair_receipt={"stop": "source_child_unsettled", "rounds": 0},
                  run_id=str(op.receipt.get("child_run_id") or ""))
            return True
        op.state, op.next_attempt_at = "pending", min(now + timedelta(minutes=1), deadline)
        op.receipt.update(status="working", source_wait_until=deadline.isoformat(), user_action=None,
                          message="Your website changed. We are checking the existing setup before continuing.")
        return True
    op.receipt.pop("source_wait_until", None)
    for child in children:
        if child is not None and child.status in {"failed", "blocked"}:
            _queue_superseded_setup_cleanup(op, child)
    values = _source_recheck_values(op, message="Your website changed, so we're reading the latest version.")
    op.payload = values["payload"]
    op.receipt = {**values["receipt"], "source_repins": count, "failure_class": "waiting", "retryable": False}
    op.receipt.pop("failure", None)
    op.state = "pending"
    op.next_attempt_at = now + timedelta(minutes=SOURCE_REPIN_MINUTES[min(count, len(SOURCE_REPIN_MINUTES)) - 1])
    logger.info("website_prepare_source_repin operation=%s connection=%s repin=%s", op.pk, op.connection_id, count)
    return True


def _canonical_article_route(route):
    """Compare equivalent listing paths while retaining root as a valid route."""
    route = str(route or "")
    return re.sub(r"/+", "/", route).rstrip("/") or "/"


def _page_ask_hidden(organization, config=None):
    """Whether this organisation's journey shows no "choose articles page" ask.

    The new journey (and the P2 cohort built on it) retired that ask
    (``founder_journey.RETIRED_ACTIONS``); an operation resting on it there is
    a silent stall (Lilia Daily Planner, waiting since 9 Nov 2026).
    """
    if organization is None or getattr(organization, "pk", None) is None:
        return False
    from .p2_foundation import legacy_opt_in_ids
    from .founder_journey_cohort import is_new_journey
    return organization.pk in legacy_opt_in_ids() or is_new_journey(organization, config)


def _page_choice_record(route, candidates, *, reason):
    """What MLAI picked and what else the scan offered; changeable in website settings."""
    alternatives = [item for item in dict.fromkeys(candidates) if item != route][:8]
    return {"version": 1, "chosen_by": "mlai", "mode": "existing", "route": route,
        "alternatives": alternatives, "reason": reason, "changeable": True}


def _page_choice_required(candidates):
    error = WebsiteAuthorityError("articles_page_choice_required", "Choose the articles page to prepare.", retryable=False)
    error.user_action = {"id": "choose_articles_page", "candidates": candidates}
    return error


def _setup_surface(config, journey, *, goal=None, organization=None, choice=None):
    """Respect a saved owner choice, then use the current scan's listing route.

    An ambiguous scan never parks an organisation on an ask its journey does
    not show (plan A9, decision D3): MLAI picks the page (the clear listing,
    else the preferred or first candidate) and records the alternatives in
    ``choice``, unless the founder's recorded consent says they choose
    (``page_policy == "pick"``), which is never overridden. The ask is also
    kept for a legacy-cohort site, whose cards render it, while
    ``ARTICLES_AUTO_PAGE_ENABLED`` is off.
    """
    from django.conf import settings
    from .website_goal import mapping
    answers = mapping(mapping(mapping(goal).get("consent")).get("answers"))
    founder_picks = answers.get("page_policy") == "pick"
    auto_page = getattr(settings, "ARTICLES_AUTO_PAGE_ENABLED", False)
    if goal is not None and answers.get("page_policy") == "explicit":
        return "existing" if answers.get("page_mode") == "existing" else "none", _canonical_article_route(answers["page_route"])
    pending = (config.article_system or {}).get("pending_article_system_setup") or {}
    if pending.get("mode") in {"existing", "none"} and pending.get("route_path"):
        return pending["mode"], _canonical_article_route(pending["route_path"])
    if auto_page and goal is not None:
        from .website_article_page import choose_page
        selection = choose_page(mapping(journey).get("discovery"), pick_when_ambiguous=founder_picks)
        if selection["requiresChoice"]:
            raise _page_choice_required(selection["candidates"])
        if choice is not None and selection["mode"] == "existing" and len(selection["candidates"]) > 1:
            choice.update(_page_choice_record(selection["route"], selection["candidates"], reason=selection["reason"]))
        return selection["mode"], selection["route"]
    discovery = (journey or {}).get("discovery") or {}
    resolution = discovery.get("resolution") or {}
    def route(item):
        if isinstance(item, str):
            return item
        if not isinstance(item, dict):
            return ""
        return item.get("route") or (item.get("metadata") or {}).get("route_path") or ""
    listing = route(resolution.get("listing_surface"))
    ranked = (resolution.get("ranked_candidates") or {}).get("listing_surface_candidates") or resolution.get("listing_surface_candidates") or []
    candidates = list(dict.fromkeys(value for item in ranked if (value := route(item))))
    if not candidates:
        candidates = list(dict.fromkeys(value for item in discovery.get("candidates", [])
            if item.get("candidate_group") == "listing_surface_candidates" and (value := route(item))))
    state = resolution.get("existence_state")
    if state == "missing":
        return "none", "/articles"
    if state == "confirmed" and (listing or candidates):
        return "existing", listing or candidates[0]
    if state == "ambiguous":
        candidates = list(dict.fromkeys(([listing] if listing else []) + candidates))
        if len(candidates) == 1:
            return "existing", candidates[0]
        if candidates:
            if founder_picks or not (auto_page or _page_ask_hidden(organization, config)):
                raise _page_choice_required(candidates)
            chosen = candidates[0]
            if choice is not None:
                choice.update(_page_choice_record(chosen, candidates,
                    reason="preferred_listing" if listing else "first_candidate"))
            return "existing", chosen
        # An "ambiguous" scan with no listing page at all has nothing to choose
        # between. Tiger Tutor (6 Nov 2026) stopped here 41 times with a
        # non-retryable "scan the repository" that no scan could change. Create
        # the default page, as choose_page() already does for an empty list.
        return "none", "/articles"
    raise WebsiteAuthorityError("article_surface_unresolved", "Scan the repository to identify an articles page before setup.", retryable=False)


def _merged_setup_surface(op, config):
    """The page this preparation's own merged setup used, for the setup that follows it.

    A setup merged without its verification kit is set up once more to install
    the kit (TalaThrive PR #40). That follow-up adopts the page the merged setup
    built, so it keeps the owner's original choice. A rescan of the merged source
    can rank build output and tag pages as candidates and would ask the owner to
    choose again (PawShare setup ccd3ea22, 23 Oct 2026).
    """
    run = _connection_setup_run(op.receipt.get("merged_setup_run_id"), config.website_connection)
    result = run.result if run is not None and isinstance(run.result, dict) else {}
    setup = result.get("article_system_setup") if isinstance(result.get("article_system_setup"), dict) else {}
    if "merged" not in {result.get("merge_status"), setup.get("merge_status")}:
        return None
    chosen = _chosen_existing_page(run)
    if chosen:
        return chosen
    # A page the merged setup created now exists at the route it built.
    built = result.get("route_path") or setup.get("route_path") or ""
    return ("existing", _canonical_article_route(built)) if isinstance(built, str) and built else None


def _superseded_setup_surface(op, config):
    """The existing page a closed setup pull request was built on, for the setup replacing it.

    Closing the pull request replaces the build, not the owner's choice of page.
    """
    return _chosen_existing_page(_connection_setup_run(op.receipt.get("superseded_setup_run_id"), config.website_connection))


def _connection_setup_run(run_id, connection):
    """A setup run of this connection's current generation, or None."""
    if not run_id or connection is None:
        return None
    from workflow_runs.models import ContentFactoryRun
    return ContentFactoryRun.objects.filter(run_id=run_id, organization_id=connection.organization_id,
        workflow="article_system_setup", run_request__website_connection_id=str(connection.pk),
        run_request__connection_generation=connection.generation).first()


def _chosen_existing_page(run):
    """The existing articles page the owner chose for a setup run, if any."""
    request = run.run_request if run is not None and isinstance(run.run_request, dict) else {}
    hint = request.get("article_surface_hint") if isinstance(request.get("article_surface_hint"), dict) else {}
    chosen = hint.get("route_path") or hint.get("listing_url") or ""
    if request.get("article_surface_mode") == "existing" and isinstance(chosen, str) and chosen:
        return "existing", _canonical_article_route(chosen)
    return None


def _setup_scan_run_id(op, config):
    """The scan this preparation's setup request names; empty when it names none."""
    pending = (config.article_system or {}).get("pending_article_system_setup") or {}
    # This attempt's completed scan outranks an earlier pending setup's ID.
    if (op.payload.get("manual_setup_example_cleanup_retry") or op.payload.get("source_reverify")
            or op.receipt.get("scan_run_id")):
        pending = {**pending, "source_scan_run_id": op.receipt.get("scan_run_id") or ""}
    return pending.get("source_scan_run_id") or op.receipt.get("scan_run_id") or ""


def _setup_needs_scan_first(op, config):
    """A preparation told to re-read its source scans before it sets up.

    A restart after a merge or a staff reset drops the saved scan and marks
    the preparation ``source_reverify``. When the stored inventory already
    matched the branch head, the journey went straight to setup and the
    request named no scan. Content Factory then planned from the saved
    settings (no publish target): a full repository-editing setup for a site
    that only needed connecting, which ran out of its model budget (mlai.au,
    27651b77 and 78e11d62, 13 Dec 2026). The owner's example-cleanup retry
    re-reads its own source facts, and a goal-owned preparation's scans stay
    with the goal runner.
    """
    if not op.payload.get("source_reverify") or op.payload.get("manual_setup_example_cleanup_retry"):
        return False
    from .website_goal_runner import owns_goal
    return not owns_goal(op) and not _setup_scan_run_id(op, config)


def _owner_request(op, context, config, step, *, user, journey=None):
    """Call existing guarded owner handlers with a complete POST request shape."""
    connection = config.website_connection
    data = {**contract_for(connection), "company_id": str(context.company.pk),
        "configuration_revision": connection.configuration_version,
        "idempotency_key": f"prepare:{op.pk}:{step}:{op.payload.get('attempt', 1)}:{op.payload.get('retry_epoch', 'initial')}",
        "retry_epoch": op.payload.get("retry_epoch", "initial"),
        "force_refresh": True}
    from . import website_goal_budget as goal_budget, website_goal as goals
    if "goal" in op.receipt and goal_budget.enabled() and step in {"setup", "scan"}:
        goal = op.receipt["goal"]
        used = goals.mapping(goal.get("budget_used"))
        from django.conf import settings
        data["goal_budget"] = {"version": 1, "goal_id": goal["goal_id"],
            "scope_digest": goals.digest(goal["scope"]),
            "remaining_active_seconds": settings.ARTICLES_GOAL_ACTIVE_SECONDS - (used.get("active_seconds") or 0),
            "remaining_model_usd": settings.ARTICLES_GOAL_MODEL_USD - (used.get("model_cost") or 0)}
    if "goal" in op.receipt and step == "setup":
        from .website_strategy import request_pin
        data.update(request_pin(op.receipt["goal"]))
        from .website_setup_consent import valid as valid_consent
        from .website_hosted_build import enabled as hosted_enabled
        if valid_consent(op.receipt["goal"]) and hosted_enabled(connection):
            data["verification_mode"] = op.receipt["goal"]["consent"]["answers"]["ci_mode"]
    elif step == "setup":
        from .website_live_verification import selected as live_url_selected
        if live_url_selected(getattr(context, "organization", None)):
            # MLAI builds the exact merged source and checks the live site; the
            # setup writes no workflow file into the founder's repository.
            data["verification_mode"] = "hosted"
    if step == "setup":
        # ARTICLES_READINESS_PIN_ENABLED: replay what worked last time unless
        # the founder or staff chose to set up again (website_readiness_rules).
        from .website_readiness_rules import setup_pin
        from .website_setup_restart import restarting
        pin = setup_pin(connection, fresh=bool(op.payload.get("repair_setup") or op.payload.get("set_up_again") or restarting(op)))
        if "strategy_pin" in data:
            pin.pop("strategy_pin", None)  # A goal's own strategy pin wins.
        data.update(pin)
        choice = {}
        pinned = _merged_setup_surface(op, config) or _superseded_setup_surface(op, config)
        if op.payload.get("article_preview"):
            from .website_article_preview import checked_selection
            inventory = (journey or journey_for_context(context, config)).get("discovery")
            requested = checked_selection(op.payload["article_preview"], inventory, connection=connection)
            selected = requested["mode"], requested["route"]
            if pinned and pinned != selected:
                raise WebsiteAuthorityError("website_configuration_changed", "The saved page changed. Check your website again.")
            pinned = selected
            data["expected_source_sha"] = requested["source_sha"]
            data["article_preview_required"] = True
        mode, surface = pinned or _setup_surface(
            config, journey or journey_for_context(context, config), goal=op.receipt.get("goal"),
            organization=getattr(context, "organization", None), choice=choice)
        if choice:
            # Shown in website settings and the setup preview; the founder can change it.
            op.receipt["article_page_choice"] = choice
        data.update(article_surface_mode=mode, article_surface_url=surface,
            source_scan_run_id=_setup_scan_run_id(op, config))
    return SimpleNamespace(user=user, data=data, method="POST", META={},
        query_params={"company_id": str(context.company.pk)}, headers={"Idempotency-Key": data["idempotency_key"]},
        _website_prepare_dispatch=True)


def _awaiting_page_choice(op):
    return (op.receipt.get("user_action") or {}).get("id") == "choose_articles_page"


def _selected_setup_child(op, config, *, run=None):
    """Recognize a saved route-choice child without changing its authority tuple."""
    if not _awaiting_page_choice(op) or op.receipt.get("child_run_id"):
        return None
    website = config.website_connection
    if op.generation != website.generation or str(op.connection_id) != str(website.pk):
        return None
    pending = (config.article_system or {}).get("pending_article_system_setup") or {}
    identifier = pending.get("setup_run_id") or pending.get("setupRunId")
    route = pending.get("route_path") or pending.get("routePath")
    candidates = (op.receipt.get("user_action") or {}).get("candidates") or []
    if not identifier or not route or pending.get("mode") != "existing" or _canonical_article_route(route) not in {_canonical_article_route(item) for item in candidates}:
        return None
    if run is None:
        from workflow_runs.models import ContentFactoryRun
        run = ContentFactoryRun.objects.filter(run_id=identifier, organization_id=website.organization_id).first()
    if (run is None or run.run_id != identifier or run.workflow != "article_system_setup"
            or run.organization_id != website.organization_id
            or str(run.domain or "").casefold().strip() != website.organization.domain.casefold().strip()):
        return None
    saved = run.run_request if isinstance(run.run_request, dict) else {}
    hint = saved.get("article_surface_hint") or {}
    if (not isinstance(hint, dict) or not hint.get("route_path") or _canonical_article_route(hint.get("route_path")) != _canonical_article_route(route)
            or saved.get("domain") and str(saved["domain"]).casefold().strip() != website.organization.domain.casefold().strip()):
        return None
    try:
        original, expected = connection_contract(saved), connection_contract(contract_for(website))
    except WebsiteAuthorityError:
        return None
    if any(original.get(key) != expected.get(key) for key in ("website_connection_id", "connection_generation", "repository_id")):
        return None
    return run


def _correlate_setup_child(op, run):
    from .website_hosted_setup_lineage import discard_for_new_setup
    discard_for_new_setup(op)
    op.receipt = {**op.receipt, "child_run_id": run.run_id, "setup_run_id": run.run_id, "current_step": "setup",
        "status": "working", "message": "Preparing your selected articles page.", "user_action": None,
        "reason_code": "", "blocked_step": None, "step_failures": {}, "last_completed": None, "retryable": False}
    op.payload = {**op.payload, "run_id": run.run_id}
    op.state, op.next_attempt_at = "pending", timezone.now()


def attach_selected_setup_run(config, run, *, company_id):
    """Hand a founder's direct route-choice setup back to its waiting prepare.

    The child retains its original workflow operation and connection fences;
    correlation never adds or changes credentials, consent or publishing proof.
    """
    website = config.website_connection
    with authority_guard(contract_for(website), action="read") as current:
        op = current.operations.select_for_update().filter(generation=current.generation, action="prepare",
            state__in=["needs_user", "pending", "running"], payload__company_id=str(company_id)).first()
        if op is None or str(op.payload.get("company_id")) != str(company_id) or _selected_setup_child(op, config, run=run) is None:
            return None
        _correlate_setup_child(op, run)
        op.save(update_fields=["receipt", "payload", "state", "next_attempt_at", "updated_at"])
    return op


def _dispatch_prepare_step(op, context, config, step, *, user, journey=None):
    from .vibe_marketing_views import VibeMarketingScanView, VibeMarketingArticleSystemSetupView, _article_capabilities_for_context
    from .website_live_verification import selected as live_url_selected
    live_url = live_url_selected(getattr(context, "organization", None)) and "goal" not in op.receipt
    if step == "permissions" and live_url:
        # Live-URL verification needs no workflow or CI grant, so a new-journey
        # founder is never sent back to GitHub for one.
        return {"status": "completed"}
    if step == "permissions":
        grants = (journey or {}).get("githubPermissions") or {}
        prerequisite = (journey or {}).get("prerequisites", {}).get("permissions") or {}
        error = WebsiteAuthorityError(prerequisite.get("reasonCode") or "github_workflow_permission_required",
            prerequisite.get("reason") or "Review GitHub permissions.", retryable=grants.get("retryable", False))
        if error.code in PERMISSION_CODES:
            error.user_action = _permission_action(config.website_connection, grants=grants)
        raise error
    if step == "verify-access":
        capabilities = _article_capabilities_for_context(context, config, force=True)
        if not capabilities.get("repositoryAccessVerified"):
            raise WebsiteAuthorityError(capabilities.get("reasonCode") or "github_access_required",
                capabilities.get("reason") or "Authorize GitHub to prepare your website.")
        return {"status": "completed", "capabilities": capabilities}
    if step in {"scan", "setup"}:
        request = _owner_request(op, context, config, step, user=user, journey=journey)
        view = VibeMarketingScanView if step == "scan" else VibeMarketingArticleSystemSetupView
        response = view().post(request)
        body = dict(response.data)
        if response.status_code >= 400:
            code = body.get("code") or body.get("error_code")
            if (step == "setup" and code in {"scan_required", "SETUP_SCAN_CONTEXT_MISSING"}
                    and body.get("next_action") == "scan" and not body.get("run_id") and not body.get("runId")):
                raise SetupSourceScanRequired()
            raise WebsiteAuthorityError(body.get("code") or body.get("error_code") or "website_prepare_unavailable",
                body.get("detail") or "Website preparation could not start.", status=response.status_code,
                retryable=body.get("retryable", response.status_code >= 500))
        return body
    from .website_verification import current_ci_attestation, discover_source_attestation, record_ci_attestation, verify_live_deployment
    website = config.website_connection
    target = website.targets.filter(generation=website.generation, target_key=config.default_publish_target_id).first()
    if live_url and step in {"ci-attestation", "verify"}:
        from .website_setup_merge_proof import carry_setup_merge_proof
        target = carry_setup_merge_proof(op, config, target)
    if target is None:
        raise WebsiteAuthorityError("verified_target_required", "Waiting for articles build and render proof.", retryable=True)
    from . import website_model_led_setup as model_led
    if target.adapter == model_led.ADAPTER and step in {"ci-attestation", "verify"}:
        observed = model_led.recheck(config, target)
        if observed is None:
            raise WebsiteAuthorityError("live_route_unavailable", "Waiting for the reviewed articles listing to deploy.", retryable=True)
        return {"status": "completed", "operation_id": str(observed.pk)}
    repository = (journey or {}).get("repository") or {}
    receipt = current_ci_attestation(website, target, capabilities={"repositorySourceSha": repository.get("observedSourceSha"),
        "repositoryBranch": repository.get("branch")}) if step == "verify" else None
    from .website_live_verification import applicable as live_url_applicable
    if live_url and receipt is None and live_url_applicable(target):
        # New-journey sites are verified by their live blog page on top of the
        # scan's build proof. A current hosted proof, when one exists, and a
        # target that needs sealed execution proof still take the CI path below.
        from .website_live_verification import verify_live_url
        try:
            verified = verify_live_url(config, target,
                setup_run_id=op.receipt.get("merged_setup_run_id") or op.receipt.get("setup_run_id") or "")
        except WebsiteAuthorityError as exc:
            from .website_live_status import enabled as ready_on_merge
            from .website_sealed_workflow import required as sealed_required
            if not (ready_on_merge() and exc.code in HOST_WAIT_CODES and not sealed_required(website, target)
                    and target.source_sha == website.verified_sha):
                raise
            # MLAI's build proof already carried this source; the host serving
            # it is a background status (website_live_status), never this step.
            return {"status": "completed"}
        return {"status": "completed", "operation_id": verified["operation_id"]}
    if receipt is None:
        from .website_connections import observed_source_sha
        source_sha = observed_source_sha(website) or repository.get("observedSourceSha") or website.verified_sha
        from .website_hosted_verification import enabled as hosted_attestation_enabled, advance as advance_hosted
        if hosted_attestation_enabled(website):
            from .website_setup_consent import valid as valid_consent
            if valid_consent(op.receipt.get("goal")) and op.receipt["goal"]["consent"]["answers"]["ci_mode"] == "hosted":
                outcome = advance_hosted(op, context, config, target, source_sha)
                if outcome["status"] != "completed":return outcome
                if step == "ci-attestation":return outcome
                website.refresh_from_db()
                target.refresh_from_db()
                receipt = current_ci_attestation(website, target, capabilities={"repositorySourceSha": source_sha, "repositoryBranch": website.branch})
                if receipt is None:raise WebsiteAuthorityError("ci_attestation_required", "Waiting for saved hosted source proof.", retryable=True)
        if receipt is None:
            proof = discover_source_attestation(website, target, source_sha)
            ci = record_ci_attestation(proof)
            receipt = ci.receipt
    if step == "verify":
        try:
            deployment = verify_live_deployment(config, data=receipt)
        except WebsiteAuthorityError as exc:
            from .website_live_status import enabled as ready_on_merge
            from .website_sealed_workflow import required as sealed_required
            if not (ready_on_merge() and exc.code in HOST_WAIT_CODES and not sealed_required(website, target)
                    and target.source_sha == website.verified_sha):
                raise
            # The source's proof is recorded; the host serving it is a
            # background status (website_live_status), never this step. A
            # target that needs sealed proof keeps its deployment wait, since
            # the journey still requires the live check for it.
            return {"status": "completed"}
        return {"status": "completed", "operation_id": str(deployment.pk)}
    return {"status": "completed", "operation_id": str(ci.pk)}


def _unverified_authorization_is_transient(op, child, code, classification, step):
    """Whether a child stopped only because its authorization check went unanswered.

    A refused connection is disconnected or regenerated, and claiming this
    operation would already have cancelled it. While the connection still
    grants the child run's saved generation, this backend is not refusing the
    run, so it is resumed (a bounded number of times) instead of waiting for
    Try again. The resumed run re-authorizes each of its actions.
    """
    from .website_run_authority import event_owned
    if event_owned(child) or code != UNVERIFIED_AUTHORIZATION_CODE or classification != "repairable":
        return False
    from .website_connections import scoped_run_contract
    contract, connection = scoped_run_contract(child), op.connection
    if (connection.state != "connected" or op.generation != connection.generation
            or str(contract.get("website_connection_id") or "") != str(connection.pk)
            or str(contract.get("connection_generation") or "") != str(connection.generation)):
        return False
    if op.receipt.get("child_resume_pending"):
        return True  # Carry out the resume already scheduled for this failure.
    return (op.receipt.get("step_failures") or {}).get(step, 0) < UNVERIFIED_AUTHORIZATION_RESUMES


def _resume_prepare_child(op, child, *, user, context):
    """Resume the saved run through existing guarded control and attempt fencing."""
    from .website_run_authority import event_owned
    if event_owned(child):
        raise RunCommandConflict("run_execution_owned", "Continue this execution from its saved run.", status=409)
    from .vibe_marketing_views import VibeMarketingRunControlView
    from .website_connections import scoped_run_contract
    request = SimpleNamespace(method="POST", user=user, META={}, query_params={}, headers={},
        data={**scoped_run_contract(child), "company_id": str(context.company.pk)})
    response = VibeMarketingRunControlView().post(request, child.run_id, "resume")
    if response.status_code >= 400:
        raise WebsiteAuthorityError(response.data.get("code") or "worker_unavailable",
            response.data.get("detail") or "The saved setup could not resume.",
            status=response.status_code, retryable=response.status_code >= 500)


def _setup_owner_action(child, setup, connection):
    status = setup.get("status")
    from . import website_setup_preview as setup_visual

    if setup_visual.required(child) and status in {"code_review_ready", "design_preview_ready", "preview_ready"}:
        visual = setup_visual.founder_preview(child, connection.organization)
        if visual:
            return {"id": "review_setup", "label": "Review setup preview", "run_id": child.run_id,
                    "integration_pending": not visual["approval_eligible"]}
        return None
    if status == "code_review_ready":
        return {"id": "review_setup", "label": "Review setup", "run_id": child.run_id,
            "url": setup.get("pr_url") or (child.result or {}).get("pr_url")}
    if status == "manual_merge_required":
        from .vibe_marketing_views import _pull_request_number_from_run
        number = _pull_request_number_from_run(child)
        return {"id": "merge_pr", "label": "Merge setup PR", "run_id": child.run_id,
            "pr_number": number, "url": setup.get("pr_url") or (child.result or {}).get("pr_url") or
                (f"https://github.com/{connection.github_repo}/pull/{number}" if number else None)}
    return None


def _reconcile_setup_approval_receipt(op, child, *, now):
    """Resolve a lost approval response only from its original approved setup PR."""
    if (op.receipt.get("reason_code") != "setup_approval_unavailable"
            or op.generation != op.connection.generation or op.connection.state != "connected"
            or child.run_id != op.receipt.get("child_run_id")
            or child.workflow != "article_system_setup"
            or child.status not in {"completed", "pr_opened"}
            or getattr(child, "approval_state", None) != "approved"
            or child.organization_id != op.connection.organization_id):
        return
    from .website_connections import scoped_run_contract
    from .vibe_marketing_views import _pull_request_number_from_run
    saved = scoped_run_contract(child)
    try:
        binding = connection_contract(saved)
    except WebsiteAuthorityError:
        return
    current = contract_for(op.connection)
    if (any(binding.get(key) != current[key] for key in
            ("website_connection_id", "connection_generation", "repository_id"))
            or any(saved.get(key) != current[key] for key in ("github_repo", "branch", "app_root"))):
        return
    number = _pull_request_number_from_run(child)
    if not number:
        return
    op.receipt["resolved_setup_approval"] = {"version": 1, "run_id": child.run_id,
        "pr_number": number, "resolved_at": now.isoformat(), "reason_code": "setup_approval_unavailable",
        "failure_occurrence_id": op.receipt.get("failure_occurrence_id"),
        "failure_fingerprint": op.receipt.get("failure_fingerprint")}
    # Preserve failure counters and the original retry window. Only the active
    # error projection is superseded; the normal review/merge policy still runs.
    for key in ("failure", "failure_fingerprint", "failure_occurrence_id", "failure_taxonomy_observation",
                "failure_taxonomy_policy_applied", "error_code", "last_error"):
        op.receipt.pop(key, None)
    op.receipt.update(reason_code="", current_step="merge", blocked_step=None, failure_class="", retryable=False,
        status="working", message="The articles setup pull request is open.", user_action=None)


def advance_prepare(identifier, *, now=None, handlers=None):
    """Advance a single leased operation by its next unmet readiness requirement."""
    now = now or timezone.now()
    op = _claim_prepare(identifier, now)
    if op is None:
        return None
    from .website_failure_scope import failure_scope
    with failure_scope(op.connection.organization_id):
        return _advance_claimed_prepare(op, now=now, handlers=handlers)


def _finish_ready(op, *, now):
    """Check the setup that this operation actually prepared before copying readiness."""
    from .website_content_files import (requires_independent_verification, setup_delivered_not_live, settle_prepare,
                                        static_candidate, verified_static_target)
    from . import website_model_led_setup as model_led
    from workflow_runs.models import ContentFactoryRun
    setup_id = op.receipt.get("setup_run_id") or op.receipt.get("child_run_id")
    child = ContentFactoryRun.objects.filter(organization_id=op.connection.organization_id,
        workflow="article_system_setup", run_id=setup_id).first() if setup_id else None
    ladder = setup_delivered_not_live(child.result) if child else None
    if (child and requires_independent_verification(child.result) and (ladder or not (
            verified_static_target(op.connection, static_candidate(child.result))
            or model_led.setup_registered(op.connection, model_led.candidate_for(child.result))))):
        if ladder:
            settle_prepare(op, child, ladder, now=now)
        else:
            setup = (child.result or {}).get("article_system_setup") or {}
            action = _setup_owner_action(child, setup, op.connection)
            if action:
                op.state, op.next_attempt_at = "needs_user", None
                op.receipt.update(status="needs_you", user_action=action, message="Review the articles setup.")
            else:
                from .website_staff_fixing import enter
                enter(op, now=now, code="setup_preview_verification_required", step="verify",
                      repair_receipt={"stop": "lower_tier_directory_proof_required", "rounds": 0}, run_id=child.run_id)
        return _finish_prepare(op, now=now)
    op.state, op.next_attempt_at = "completed", None
    op.receipt.update(status="ready", message="Your website is ready for articles.", current_step="ready", user_action=None)
    return _finish_prepare(op, now=now)


def _advance_claimed_prepare(op, *, now, handlers):
    """Advance the original lease inside its saved organization's B1 scope."""
    step = op.receipt.get("current_step") or "verify-access"
    from . import staff_setup_recovery
    if staff_setup_recovery.retains_child(op):
        return staff_setup_recovery.follow(op, now=now)
    from . import staff_verified_setup_recovery
    if staff_verified_setup_recovery.holds(op):
        return staff_verified_setup_recovery.follow(op, now=now)
    try:
        context, config, user = _prepare_context(op)
        if op.receipt.get("source_wait_until") and _repin_to_current_source(op, now=now):
            return _finish_prepare(op, now=now)
        from .website_first_article_billing import reservation_ready
        if not reservation_ready(op):
            op.state,op.next_attempt_at="pending",now+timedelta(minutes=1)
            op.receipt.update(status="working",message="Completing the previous article credit.",user_action=None)
            return _finish_prepare(op,now=now)
        from .website_goal_runner import owns_goal
        journey = journey_for_context(context, config)
        journey = _cleanup_retry_journey(op, context, config, journey)
        from .website_goal_runner import owns_goal, goal_journey, ready
        if owns_goal(op):
            journey = goal_journey(op, context, config, journey, now=now)
            if getattr(op, "_goal_wait", False):
                return _finish_prepare(op, now=now)
        if ready(op, journey):
            return _finish_ready(op, now=now)
        if (journey.get("nextAction") or {}).get("id")=="first-article":
            from .website_first_article import advance as advance_first_article
            step="first-article"
            advance_first_article(op,context,config,user=user,now=now)
            return _finish_prepare(op,now=now)
        child_id = op.receipt.get("child_run_id")
        if (owns_goal(op) and getattr(op, "_goal_milestone", None) in {"access", "understood"}
                and child_id == op.receipt.get("setup_run_id")):
            child_id = None
        child = None
        if not child_id:
            child = _selected_setup_child(op, config)
            if child:
                _correlate_setup_child(op, child)
                child_id = child.run_id
            elif _awaiting_page_choice(op):
                pending = (config.article_system or {}).get("pending_article_system_setup") or {}
                if pending.get("status") == "pending_generation" and pending.get("mode") == "existing":
                    # Progress may arrive while the owner's queue request is
                    # still in flight. Do not start another differently keyed
                    # setup before its saved child identity is confirmed.
                    raise WebsiteAuthorityError("website_setup_dispatch_pending",
                        "Waiting for the selected articles setup request to finish queuing.", retryable=True)
            elif not owns_goal(op):
                child = _return_to_open_setup_pr(op, config, journey)
                child_id = child.run_id if child else None
        if child_id:
            from workflow_runs.models import ContentFactoryRun
            child = child or ContentFactoryRun.objects.filter(run_id=child_id, organization_id=op.connection.organization_id).first()
            setup = ((child.result or {}).get("article_system_setup") or {}) if child else {}
            if child and child.workflow == "article_system_setup" and "pr_closed" in {(child.result or {}).get("merge_status"), setup.get("merge_status")}:
                # The owner closed this setup's pull request on GitHub; a new setup replaces it below.
                _begin_replacement_setup_attempt(op, child)
                child = None
            if child:
                _reconcile_setup_approval_receipt(op, child, now=now)
                if child.workflow == "article_system_setup":
                    # MLAI's own older open setup pull requests of this generation
                    # are superseded by this one (La Vie #37 beside #38, 16 Nov 2026).
                    from .website_superseded_setup_prs import close_superseded_setup_prs
                    close_superseded_setup_prs(op, child)
            from .website_content_files import setup_delivered_not_live
            content_files = (setup_delivered_not_live(child.result)
                             if child and child.workflow == "article_system_setup" else None)
            if content_files is not None:
                # Plan C7: Content Factory's last setup rung delivered the
                # articles as files. Never Ready, never merged for the founder
                # as a setup, never a published article.
                from .website_content_files import settle_prepare
                settle_prepare(op, child, content_files, now=now)
                return _finish_prepare(op, now=now)
            if child and child.workflow == "article_system_setup":
                from .website_setup_preview_views import await_exact_setup
                waiting = await_exact_setup(op, child, context, user=user, now=now)
                if waiting is not False:
                    return _finish_prepare(op, now=now) if waiting else None
            owner_action = _setup_owner_action(child, setup, op.connection) if child and child.workflow == "article_system_setup" else None
            if owner_action:
                if (owns_goal(op) and not owner_action.get("integration_pending")
                        and not any(item["name"] == "previewed" and item["state"] == "passed"
                            for item in op.receipt["goal"]["milestones"])):
                    raise WebsiteAuthorityError("setup_preview_verification_required", "Waiting for the exact setup preview proof.", retryable=True)
                op.state, op.next_attempt_at = "needs_user", None
                op.receipt.update(status="needs_you", failure_class="needs_user", user_action=owner_action,
                    message="Review the articles setup." if owner_action["id"] == "review_setup" else "Merge the articles setup pull request.")
                return _finish_prepare(op, now=now)
            setup_review_ready = bool(child and child.workflow == "article_system_setup" and
                child.status in {"needs_review", "awaiting_approval", "approval_required", "pr_opened", "publish_bundle_ready"} and
                setup.get("status") in {"preview_ready", "pr_created", "completed", "ready", "adopted_existing_surface", "adopted"})
            if child and not setup_review_ready and child.status not in {"completed", "failed", "blocked", "cancelled", "denied"}:
                op.state, op.next_attempt_at = "pending", now + timedelta(minutes=1)
                return _finish_prepare(op, now=now)
            if child and child.status in {"failed", "blocked", "cancelled", "denied"}:
                from .website_run_authority import event_owned, wait_for_execution
                if event_owned(child):
                    wait_for_execution(op, child, now=now)
                    return _finish_prepare(op, now=now)
                if _retain_setup_example_cleanup(op, child):
                    return _finish_prepare(op, now=now)
                result = child.result or {}
                code = result.get("error_code") or setup.get("error_code") or "website_prepare_step_failed"
                classification = failure_class(code, result, retryable=result.get("retryable") is True)
                if _unverified_authorization_is_transient(op, child, code, classification, step):
                    classification = "transient"
                message = getattr(child, "error", "") or result.get("error") or result.get("message") or "The website step could not finish."
                if classification == "transient" and op.receipt.get("child_resume_pending"):
                    _resume_prepare_child(op, child, user=user, context=context)
                    op.receipt.pop("child_resume_pending", None)
                    op.state, op.next_attempt_at = "pending", now + timedelta(minutes=1)
                    op.receipt.update(status="working", message="Resuming the saved website setup.")
                    return _finish_prepare(op, now=now)
                if (step == "setup" and code == "SETUP_SCAN_CONTEXT_MISSING" and child.workflow == "article_system_setup"
                        and child.status in {"failed", "blocked"}
                        and not (getattr(child, "run_request", None) or {}).get("dispatch_pending_resolution")):
                    error = SetupSourceScanRequired()
                else:
                    error = WebsiteAuthorityError(code, message, retryable=classification == "transient")
                error.result = {**result, "failure_class": classification}
                error.user_action = result.get("user_action") or setup.get("user_action")
                prepare_failure(op, step, error, now=now)
                if classification == "transient" and op.state == "pending":
                    op.receipt["child_resume_pending"] = True
                elif op.state == "needs_attention" and op.receipt.get("status") != "staff_fixing":
                    # B11: a staff fix asks nothing of the founder.
                    op.receipt["user_action"] = {"id": "open_run", "label": "Open setup run", "run_id": child_id}
                return _finish_prepare(op, now=now)
            if child and child.workflow == "article_system_setup":
                if owns_goal(op) and not any(item["name"] == "previewed" and item["state"] == "passed"
                        for item in op.receipt["goal"]["milestones"]):
                    raise WebsiteAuthorityError("setup_preview_verification_required", "Waiting for the exact setup preview proof.", retryable=True)
                merge = maybe_merge_prepared_setup(child, context, config, user=user, goal=op.receipt.get("goal"),
                    **({"preview_only": True} if op.payload.get("article_preview") else {}))
                if merge.get("status") == "needs_user":
                    review = merge["user_action"].get("id") == "review_setup" and not merge["user_action"].get("pr_number")
                    op.state, op.next_attempt_at = "needs_user", None
                    op.receipt.update(status="needs_you", current_step="setup" if review else "merge",
                        message=merge.get("message") or ("Review the articles setup preview, then approve it to open the setup pull request."
                            if review else "Merge the articles setup pull request."),
                        user_action=merge["user_action"])
                    return _finish_prepare(op, now=now)
                if merge.get("status") == "pending":
                    op.state, op.next_attempt_at = "pending", now + timedelta(minutes=2)
                    return _finish_prepare(op, now=now)
                if merge.get("status") == "completed" and op.receipt.get("merged_setup_run_id") != child.run_id and (
                        "merged" in {(child.result or {}).get("merge_status"), setup.get("merge_status")}):
                    # Re-read the merged branch head (source_reverify forces it) before choosing a step.
                    _begin_post_merge_attempt(op, child)
                    op.state, op.next_attempt_at = "pending", now
                    return _finish_prepare(op, now=now)
                if merge.get("status") == "superseded":
                    # The pull request was closed on GitHub, so a new setup replaces it below.
                    _begin_replacement_setup_attempt(op, child)
            op.receipt.pop("child_run_id", None)
        # Access probes may change the next requirement immediately; bound the
        # same-pass continuation to one probe plus one actual work dispatch.
        for _ in range(2):
            next_action = journey.get("nextAction") or {}
            step = next_action.get("id")
            if step == "prepare":
                # The owner's "Check website again" names this preparation; for
                # it, that requirement is re-attesting the current source.
                step = "ci-attestation"
            blocked = next((item for item in journey.get("steps", []) if item.get("status") != "complete"), {})
            if not step:
                step = blocked.get("id") or op.receipt.get("current_step") or "prepare"
                op.receipt.update(current_step=step, blocked_step=step)
                raise WebsiteAuthorityError(blocked.get("reasonCode") or blocked.get("reason_code") or journey.get("reasonCode") or "website_prepare_blocked",
                    blocked.get("reason") or blocked.get("message") or journey.get("reason") or "Website preparation needs attention.", retryable=False)
            if step in {"permissions", "setup"}:
                # Plan C15: articles that live in a CMS or database can't be
                # wired by any tier. Stop honestly before any setup run, charge
                # or staff alert, once the scan of this source says so. Only at
                # repository selection: a site whose setup already ran (an open
                # or merged setup pull request, or a verified integration) is
                # never closed by a later scan.
                from . import website_cms_content as cms_content
                observed = (journey.get("repository") or {}).get("observedSourceSha") or ""
                cms = cms_content.classification(journey.get("discovery"), source_sha=observed)
                if cms is not None and not cms_content.setup_already_ran(op, journey, source_sha=observed):
                    cms_content.stop(op, cms, now=now, source_sha=observed or (journey.get("discovery") or {}).get("sourceSha") or "")
                    return _finish_prepare(op, now=now)
            if step == "setup" and not op.payload.get("repair_setup"):
                from .website_connections import settled_setup_run
                if settled_setup_run(op.connection, source_sha=(journey.get("repository") or {}).get("observedSourceSha") or ""):
                    # Another setup on this head would re-stamp its marker and open
                    # another PR. Wait for the branch's own CI proof instead.
                    step = "ci-attestation"
            if step == "setup" and _setup_needs_scan_first(op, config):
                step = "scan"
            digest = evidence_digest({"prerequisites": journey.get("prerequisites"), "capabilities": journey.get("capabilities")})
            if op.receipt.get("last_completed") == {"step": step, "facts_digest": digest}:
                raise WebsiteAuthorityError("prepare_no_progress", blocked.get("reason") or next_action.get("label") or "Website preparation needs attention.", retryable=False)
            from . import website_prepare_setup_cap as setup_cap
            from . import website_prepare_sticky_stop as sticky
            budget = sticky.scan_budget_reached(op, now=now) if step == "scan" else None
            if budget is not None:
                # Scans count toward the child-dispatch budget too (plan B3):
                # each push used to buy one more scan of an unchanged failure.
                sticky.hold_for_budget(op, budget, now=now)
                saved = _finish_prepare(op, now=now)
                if saved is not None:
                    sticky.queue_budget_alert(saved.connection, saved, scope=budget[0], count=budget[1],
                        limit=budget[2], now=now)
                return saved
            if step == "setup" and setup_cap.reached(op):
                from .website_setup_refresh import replacement_dispatch_allowed
                source = (journey.get("repository") or {}).get("observedSourceSha")
                if not replacement_dispatch_allowed(op, source):
                    # Facts changing on every pass never repeat a digest; the
                    # operation's own setup count bounds that loop instead.
                    setup_cap.hold(op, now=now)
                    saved = _finish_prepare(op, now=now)
                    if saved is not None:
                        setup_cap.alert(saved, now=now)
                    return saved
            op.receipt.update(current_step=step, blocked_step=None, reason_code="", retryable=False,
                status="working", message=f"Preparing articles: {step.replace('-', ' ')}.", user_action=None)
            handler = (handlers or {}).get(step)
            outcome = handler(op, context, config, user=user) if handler else _dispatch_prepare_step(op, context, config, step, user=user, journey=journey)
            run_id = (outcome or {}).get("run_id") or (outcome or {}).get("runId")
            if run_id:
                if step == "setup":
                    from .website_hosted_setup_lineage import discard_for_new_setup
                    discard_for_new_setup(op)
                    setup_cap.record(op, run_id)
                elif step == "scan":
                    sticky.record_scan(op, run_id)
                from . import website_prepare_counters as counters
                counters.count_child(op, run_id)
                op.receipt.update(child_run_id=run_id, **{f"{step}_run_id": run_id})
                op.payload = {**op.payload, "run_id": run_id}
                break
            if (outcome or {}).get("status") == "pending":
                op.state, op.next_attempt_at = "pending", now + timedelta(minutes=1)
                return _finish_prepare(op, now=now)
            steps = list(op.receipt.get("completed_steps") or [])
            if step not in steps:
                steps.append(step)
            op.receipt["completed_steps"] = steps
            forced = (outcome or {}).get("capabilities") if step == "verify-access" else None
            if forced is not None:
                journey = journey_for_context(context, config, capabilities=forced)
                if owns_goal(op):
                    journey = goal_journey(op, context, config, journey, now=now)
                digest = evidence_digest({"prerequisites": journey.get("prerequisites"), "capabilities": journey.get("capabilities")})
            if ready(op, journey):
                return _finish_ready(op, now=now)
            op.receipt["last_completed"] = {"step": step, "facts_digest": digest}
            if forced is not None and (journey.get("nextAction") or {}).get("id") != step:
                continue
            break
        op.state, op.next_attempt_at = "pending", now + timedelta(minutes=1)
    except WebsiteAuthorityError as exc:
        prepare_failure(op, step, exc, now=now)
    except Exception as exc:
        # Preserve stack locations without logging provider exception bodies.
        logger.exception("website_prepare unexpected operation=%s company=%s connection=%s generation=%s step=%s error_type=%s",
            op.pk, op.payload.get("company_id"), op.connection_id, op.generation, step, type(exc).__name__,
            exc_info=(RuntimeError, RuntimeError("Unexpected prepare dispatch failure"), exc.__traceback__))
        code = "website_prepare_unavailable"
        from .website_github_failure import taxonomy_active
        if taxonomy_active():
            from django.db import OperationalError
            from integrations import http_client
            code = "website_prepare_dependency_transient" if isinstance(exc, (http_client.exceptions.Timeout,
                http_client.exceptions.ConnectionError, OperationalError, TimeoutError)) else "website_prepare_contract_invalid"
        prepare_failure(op, step, WebsiteAuthorityError(code,
            "Website preparation is temporarily unavailable. It will retry automatically.", retryable=True), now=now)
    return _finish_prepare(op, now=now)


def advance_prepares_for_connection(connection_id):
    """Wake current preparation after scan, setup or CI callbacks commit."""
    from .website_wakeups import enabled as event_wakes_enabled, queue_wake
    if event_wakes_enabled():
        return int(queue_wake(connection_id, signal={"kind": "trusted_callback", "success": True}) is not None)
    current = WebsiteConnectionOperation.objects.filter(connection_id=connection_id, action="prepare",
        state__in=["pending", "needs_user"], connection__generation=F("generation"))
    current.update(state="pending", next_attempt_at=timezone.now(), updated_at=timezone.now())
    return current.count()


def wake_prepare_after_commit(connection_id):
    """Wake the scheduler only once the callback's authority transaction commits."""
    transaction.on_commit(lambda: advance_prepares_for_connection(connection_id), robust=True)


def wake_prepare_for_source(connection_id, *, organization_id, owned_merge_run_id="", source_sha="", carried=False):
    """Source changes reopen the current operation without granting new consent.

    Stopping preparation keeps its setup pull request publishable, so an owned
    merge of a current-generation setup (MLAI's Publish, or the owner merging
    that verified pull request on GitHub) also reopens a cancelled preparation
    to verify that setup. Any other push leaves stopped work stopped.

    With sticky stops (plan B3, ``website_prepare_sticky_stop``) a push that is
    not an owned merge re-opens a ``needs_attention`` or ``stopped`` preparation
    only when the change can alter its outcome, and leaves a finished one whose
    proof the push carried (``carried``) to the free carried re-check.
    ``source_sha`` is the pushed head.
    """
    from .website_models import WebsiteConnection
    from .models import OrganizationContentConfig
    from founder_tools.models import VibeRaisingCompany
    from workflow_runs.models import ContentFactoryRun
    connection = WebsiteConnection.objects.select_related("organization", "authorized_by").filter(
        pk=connection_id, organization_id=organization_id, state="connected").first()
    if connection is None or connection.authorized_by is None:
        return None
    config = OrganizationContentConfig.objects.filter(website_connection=connection).first()
    company = VibeRaisingCompany.objects.filter(organization_id=organization_id,
        profile__user_id=connection.authorized_by_id).first()
    if config is None or company is None:
        return None
    from .website_goal_runner import wake_goal_for_source, owns_goal, terminal_first_article_goal
    from .website_goal import enrolled
    latest = connection.operations.filter(generation=connection.generation, action="prepare").order_by("-created_at", "-pk").first()
    # A flag rollback cannot turn the finished original paid goal into legacy
    # source work. A new first article requires an explicit owner submission.
    from .staff_setup_recovery import retains_child
    from .staff_verified_setup_recovery import holds
    if latest and (terminal_first_article_goal(latest) or retains_child(latest) or holds(latest)):
        return None
    from .website_readiness_rules import holds_prepare
    if not owned_merge_run_id and not carried:
        from .article_recovery_checks import holds_push
        if holds_push(connection, latest):
            from .website_prepare_sticky_stop import settle_source_scans
            settle_source_scans(connection, latest, source_sha=source_sha)
            return None
    if not owned_merge_run_id and holds_prepare(connection):
        # The readiness record holds this website Ready: its own verify-only
        # check owns the source change; a full setup needs an explicit action.
        return None
    if latest:
        from .website_run_authority import owned_goal_child
        if owned_goal_child(latest, include_completed=False) is not None:
            return latest
    if latest and not owned_merge_run_id and not owns_goal(latest) and latest.state in {"running", "pending"}:
        child_ids = {value for value in (latest.receipt.get("hosted_verification_run_id"),
                                        latest.receipt.get("child_run_id") or latest.payload.get("run_id")) if value}
        if child_ids and ContentFactoryRun.objects.filter(organization_id=organization_id, run_id__in=child_ids).exclude(
                status__in=SETTLED_CHILD_STATUSES).exists():
            # The current child still owns its lease. Its source guard will either
            # finish on the latest head or start a bounded re-pin after settlement.
            return latest
    if enrolled(connection.organization_id) and latest and owns_goal(latest):
        return wake_goal_for_source(config, company_id=company.pk, user=connection.authorized_by, now=timezone.now())
    if not owned_merge_run_id and latest is not None:
        from . import website_prepare_sticky_stop as sticky
        if sticky.hold_push(connection, latest, source_sha=source_sha, carried=carried):
            return None
    if not owned_merge_run_id and _source_check_owns_push(connection, config, latest):
        # The push's own source check rescans for build proof at the new commit
        # and checks the live page; reopening a finished preparation here only
        # ran an inventory scan and stopped at the old commit's proof (MLAI, 17 Nov 2026).
        return None
    op = start_prepare(config, company_id=company.pk, user=connection.authorized_by)
    reopenable = ["completed", "needs_user", "needs_attention", "pending", "stopped"]
    owned_setup = bool(owned_merge_run_id) and ContentFactoryRun.objects.filter(run_id=owned_merge_run_id,
        organization_id=organization_id, workflow="article_system_setup", run_request__website_connection_id=str(connection.pk),
        run_request__connection_generation=connection.generation).exists()
    if owned_setup:
        reopenable.append("cancelled")
    values = _source_recheck_values(op, message="Rechecking the changed website source.",
        merged_setup_run_id=owned_merge_run_id if owned_setup else "")
    # A recovery or scheduler may have claimed the parent while this webhook prepared its recheck.
    reopened = WebsiteConnectionOperation.objects.filter(pk=op.pk, generation=connection.generation,
        updated_at=op.updated_at, state__in=reopenable).update(**values, updated_at=timezone.now())
    if not reopened:
        return None
    _adopt_source_checks(connection, op)
    return op


# A finished preparation's states. A push never needs it reopened when the
# push's own source check can re-verify the website on its own.
SOURCE_CHECK_OWNS_PUSH_STATES = frozenset({"completed", "needs_attention"})


def _source_check_owns_push(connection, config, latest):
    """Whether a customer push is left to its own source check instead of reopening preparation.

    Preparation's source recheck dispatches an inventory scan, which records no
    build proof, then checks the live page against the selected target's older
    commit, so GitHub's moved branch fails it with ``website_source_changed``
    and the source check it adopted never runs. A live-URL website's source
    check runs the setup scan that records build proof at the pushed commit and
    then the live check, which moves the verified commit and clears the
    ``repository_source_changed`` blocker. Preparation still in progress keeps
    reopening; ``ARTICLES_SOURCE_CHECK_OWNS_PUSH_ENABLED`` (default on) restores
    the old behaviour.
    """
    from django.conf import settings
    if not getattr(settings, "ARTICLES_SOURCE_CHECK_OWNS_PUSH_ENABLED", True):
        return False
    if latest is None or latest.state not in SOURCE_CHECK_OWNS_PUSH_STATES:
        return False
    target_key = getattr(config, "default_publish_target_id", "") or ""
    target = connection.targets.filter(generation=connection.generation, target_key=target_key).first() if target_key else None
    if target is None:
        return False
    from .website_reconciliation import _renews_by_live_url
    return bool(_renews_by_live_url(connection, target))


# Cancellation bookkeeping stays with the cancel follow-up that owns the cleanup.
SOURCE_RECHECK_DROPPED_RECEIPT_KEYS = frozenset({"scan_run_id", "setup_run_id", "completed_steps", "deployment_wait_started_at",
    "transient_started_at", "child_resume_pending", "remote_effects", "remote_outcome_unknown", "remote_cleanup_pending",
    "cancellation_undoes_remote_writes",
    # A scan-budget hold is judged again at the next scan (plan B3).
    "child_dispatch_budget", "hosted_verifier_recovery_v1", "verification_recovery"})


def _source_recheck_values(op, *, message, merged_setup_run_id=""):
    """Fields that restart preparation at a fresh check of the selected source.

    A new attempt and dispatch epoch mean no earlier child or request key is
    replayed. Consent, the saved company and the requesting owner are kept.
    """
    receipt = {key: value for key, value in op.receipt.items() if key not in SOURCE_RECHECK_DROPPED_RECEIPT_KEYS}
    if merged_setup_run_id:
        receipt["merged_setup_run_id"] = merged_setup_run_id
    return {"state": "pending", "next_attempt_at": timezone.now(),
        "receipt": {**receipt, "status": "working", "current_step": "scan", "deployment_attempts": 0,
            "step_failures": {}, "user_action": None, "last_completed": None, "child_run_id": None, "message": message},
        "payload": {**{key: value for key, value in op.payload.items() if key not in {"run_id", "repair_setup"}},
            "source_reverify": True, "attempt": op.payload.get("attempt", 1) + 1, "retry_epoch": uuid4().hex}}


def _adopt_source_checks(connection, op):
    """The reopened preparation now owns any queued source check of this generation.

    Under the readiness recheck rules a verify-only check (``payload.verify_only``)
    is never adopted: it is the cheap check the stored record waits on.
    """
    pending = connection.operations.filter(generation=connection.generation, action="source-reverify", state="pending")
    from .website_readiness_rules import enabled_for
    if enabled_for(connection):
        adopted = [pk for pk, payload in pending.values_list("pk", "payload") if not (payload or {}).get("verify_only")]
        pending = pending.filter(pk__in=adopted)
    pending.update(
        state="completed", receipt={"status": "managed_by_prepare", "prepare_operation_id": str(op.pk),
            "repository_modified": False}, updated_at=timezone.now())


# A lapse that re-verification cannot repair. Retrying such a completed
# preparation stays a harmless replay; its own action is shown instead.
READINESS_LAPSES_WITHOUT_RECHECK = frozenset({"website_disconnected", "website_publishing_paused", "website_writes_paused",
    "repository_changed", "publishing_adapter_required"})


def _readiness_lapsed(config, connection):
    """Whether a completed preparation's website has lost current publication proof.

    Accepted CI and live receipts expire after VERIFICATION_MAX_AGE, and a push
    revokes readiness until its source is verified. Reads saved state only.
    """
    from .activation import durable_integration_evidence
    evidence = durable_integration_evidence(config, connection)
    if evidence.get("reasonCode") in READINESS_LAPSES_WITHOUT_RECHECK:
        return False
    return not (evidence.get("verified") is True and evidence.get("publishingVerified") is True)


def _begin_post_merge_attempt(op, child):
    """Give the steps after this worker's own setup merge a fresh request identity.

    The merge's push webhook cannot reopen an operation this worker still holds,
    so a rescan or check reusing the pre-merge keys would conflict.
    """
    if op.receipt.get("merged_setup_run_id") == child.run_id:
        return  # A replay after the local transition cannot rotate its identity again.
    from .website_hosted_setup_lineage import retain_post_merge_inputs
    retain_post_merge_inputs(op, child)
    op.payload = {**{key: value for key, value in op.payload.items() if key not in {"run_id", "repair_setup"}},
        "attempt": op.payload.get("attempt", 1) + 1, "retry_epoch": uuid4().hex, "source_reverify": True}
    for key in ("scan_run_id", "setup_run_id", "completed_steps", "last_completed"):
        op.receipt.pop(key, None)
    op.receipt["merged_setup_run_id"] = child.run_id


def _begin_replacement_setup_attempt(op, child):
    """Give the setup that replaces a closed setup pull request its own request identity.

    Try again on a setup waiting for review is a recheck: it keeps the attempt and
    retry epoch. The setup replacing a pull request the owner then closed reused
    the closed setup's request key, so Content Factory replayed that run instead
    of starting a new one (La Vie, la-vie#30 / c12e1329, 23 Oct 2026).
    """
    if op.receipt.get("superseded_setup_run_id") == child.run_id:
        return  # A replay after the local transition cannot rotate its identity again.
    from .website_hosted_setup_lineage import discard_for_new_setup
    discard_for_new_setup(op)
    op.payload = {**{key: value for key, value in op.payload.items() if key != "run_id"},
        "attempt": op.payload.get("attempt", 1) + 1, "retry_epoch": uuid4().hex}
    for key in ("setup_run_id", "completed_steps", "last_completed"):
        op.receipt.pop(key, None)
    op.receipt["superseded_setup_run_id"] = child.run_id


def _return_to_open_setup_pr(op, config, journey):
    """Resume the owner's open setup pull request instead of starting over.

    Retrying or preparing again must not replace an approved setup that only
    waits to be published. A pull request built on an older branch head is
    stale and is not resumed.
    """
    from .website_connections import open_setup_pr_run, setup_kit_check_failed
    source_sha = (journey.get("repository") or {}).get("observedSourceSha") or ""
    run = open_setup_pr_run(op.connection, source_sha=source_sha)
    if run is None or (op.payload.get("repair_setup") and setup_kit_check_failed(run)):
        # The owner cannot fix MLAI's own verification job on this pull request;
        # their Try again builds a new setup and kit instead of re-reading it.
        return None
    from .website_hosted_setup_lineage import discard_for_new_setup
    discard_for_new_setup(op)
    op.receipt = {**op.receipt, "child_run_id": run.run_id, "setup_run_id": run.run_id, "current_step": "merge",
        "status": "working", "message": "Returning to your articles setup pull request.", "user_action": None,
        "reason_code": "", "blocked_step": None, "step_failures": {}, "last_completed": None, "retryable": False}
    op.payload = {**op.payload, "run_id": run.run_id}
    _restore_pending_setup_pr(config, run)
    return run


def _restore_pending_setup_pr(config, run):
    """Point the saved setup back at the open pull request the owner will publish."""
    from .vibe_marketing_views import _pull_request_number_from_run
    result = run.result if isinstance(run.result, dict) else {}
    setup = result.get("article_system_setup") if isinstance(result.get("article_system_setup"), dict) else {}
    article_system = dict(config.article_system or {})
    pending = dict(article_system.get("pending_article_system_setup") or {})
    status = str(setup.get("status") or result.get("status") or "pr_created")
    merge = str(setup.get("merge_status") or result.get("merge_status") or "not_merged")
    pr_url = str(result.get("pr_url") or setup.get("pr_url") or "")
    number = _pull_request_number_from_run(run)
    stamp = timezone.now().isoformat()
    pending.update({"setupRunId": run.run_id, "setup_run_id": run.run_id, "prUrl": pr_url, "pr_url": pr_url,
        "prNumber": number, "pr_number": number, "status": status, "setupStatus": status, "setup_status": status,
        "mergeStatus": merge, "merge_status": merge, "currentStep": "create_pull_request",
        "current_step": "create_pull_request", "setupCurrentStep": "create_pull_request",
        "setup_current_step": "create_pull_request", "retryAvailable": False, "retry_available": False,
        "updatedAt": stamp, "updated_at": stamp})
    article_system["pending_article_system_setup"] = pending
    config.article_system = article_system
    config.save(update_fields=["article_system", "updated_at"])


def maybe_merge_prepared_setup(run, context, config, *, user, goal=None, preview_only=False):
    """Use the shared merge path after exact preview and current consent checks."""
    from .vibe_marketing_views import _pull_request_number_from_run, _attempt_setup_publish_merge
    setup = (run.result or {}).get("article_system_setup") or {}
    number = _pull_request_number_from_run(run)
    if setup.get("merge_status") == "merged" or (run.result or {}).get("merge_status") == "merged":
        return {"status": "completed"}
    if not number:
        if run.status == "completed" and (run.result or {}).get("adopted") is True:
            return {"status": "completed"}
        return approve_prepared_setup(run, context, config, user=user, goal=goal, preview_only=preview_only)
    url = f"https://github.com/{config.website_connection.github_repo}/pull/{number}"
    action = {"id": "merge_pr", "label": f"Merge PR #{number}", "pr_number": number, "url": url}
    # The setup run's Publish (in MLAI Chat) verifies and merges this pull request.
    publish = {"status": "needs_user", "message": f"Your articles setup pull request #{number} is ready. Open the setup to publish it.",
        "user_action": {"id": "review_setup", "label": "Review and publish", "run_id": run.run_id, "pr_number": number, "url": url}}
    if config.requires_review:
        return publish
    from .website_setup_owner_approval import may_merge_setup, approved_run_choice
    organization = getattr(context, "organization", None) or getattr(config, "organization", None)
    owner_clicked = may_merge_setup(organization=organization, run=run)
    if preview_only and owner_clicked is None:
        return publish
    if owner_clicked is False:
        # The owner's click decides (decision 12). "Let me review it on GitHub"
        # leaves the pull request for them; without a click nothing merges.
        if approved_run_choice(organization=organization, run=run) == "manual":
            return {"status": "needs_user", "message": "Your change is waiting on GitHub. Approve it on GitHub when you're ready.",
                "user_action": action}
        return publish
    from .p2_foundation import run_merge_policy, BACKEND_WORKER
    if run_merge_policy(run) == BACKEND_WORKER:
        return {"status": "pending"}
    # The owner's "Add to my website" names this run: GitHub, not a guess from
    # its rules listing, decides whether the MLAI app may merge past a review rule.
    outcome = _attempt_setup_publish_merge(run=run, context=context, automatic=True,
        **({"owner_consented": True} if owner_clicked is True else {}))
    kind = outcome.get("outcome")
    if kind in {"merged", "waiting", "auto_merge_pending"}:
        return {"status": "pending"}
    if kind == "closed":
        return {"status": "superseded"}
    if kind == "error" and outcome.get("code") == "setup_verification_required":
        # Only the owner's Publish re-verifies a pull request whose head changed
        # after its preview passed. Preparation waits for them; it never retries.
        return publish
    if kind == "checks_failed":
        raise WebsiteAuthorityError("setup_checks_failed", outcome.get("detail") or "Setup checks failed.", retryable=False)
    if kind == "error":
        code = outcome.get("code") or "github_temporarily_unavailable"
        raise WebsiteAuthorityError(code, outcome.get("detail") or "Waiting for GitHub setup merge.",
            retryable=outcome.get("retryable", code == "github_temporarily_unavailable"))
    return {"status": "needs_user", "user_action": action}


def _setup_preview_proven_for_review(run, head_sha):
    """True once a pending setup's exact preview proof has passed for its branch head.

    Automatic approval can still be ineligible (a platform-deployed preview skips the
    local build, or the verified source moved). Waiting longer cannot change that.
    """
    result = run.result if isinstance(run.result, dict) else {}
    setup = result.get("article_system_setup") or {}
    gates = result.get("directory_quality_gates") or {}
    proof = result.get("directory_quality_verification") or {}
    preview = result.get("live_preview") or result.get("livePreview") or {}
    if not all(isinstance(item, dict) for item in (setup, gates, proof, preview)):
        return False
    return bool(
        head_sha
        and run.workflow == "article_system_setup"
        and run.status in {"awaiting_approval", "approval_required"} and run.approval_state == "approval_required"
        and result.get("status") == "preview_ready" and setup.get("status") == "preview_ready"
        and setup.get("setup_run_id") == run.run_id
        and result.get("branch_commit_sha") == head_sha and setup.get("branch_commit_sha") == head_sha
        and preview.get("exactRender") is True and preview.get("commitSha") == head_sha
        and proof.get("status") == "passed" and proof.get("commit_sha") == head_sha
        and proof.get("preview_identity") == f"commit:{head_sha}" and proof.get("completed_at")
        and gates.get("status") == "passed"
    )


# How long a recorded owner approval may wait for its run to leave approval
# before preparation offers the review again (the approve may have failed).
OWNER_APPROVAL_SETTLE = timedelta(minutes=5)


def _setup_left_approval(run):
    """Whether a setup run is past its approval (its approve reached Content Factory)."""
    return not (run.status in {"awaiting_approval", "approval_required"} or run.approval_state == "approval_required")


def _owner_approval_recent(organization, *, now=None):
    """Whether the owner's recorded setup approval is younger than ``OWNER_APPROVAL_SETTLE``."""
    from django.utils.dateparse import parse_datetime
    from . import founder_journey_cohort as cohort
    marker = cohort.read_marker(organization)
    approval = marker.get("setupApproval") if isinstance(marker, dict) else None
    stamp = parse_datetime(str(approval.get("at") or "")) if isinstance(approval, dict) else None
    if stamp is None or timezone.is_naive(stamp):
        return False
    now = now or timezone.now()
    return now - OWNER_APPROVAL_SETTLE <= stamp <= now + timedelta(minutes=1)


def approve_prepared_setup(run, context, config, *, user, goal=None, preview_only=False):
    """Use the existing setup control only after exact automatic preview proof."""
    from .website_connections import _verified_setup_run_base, scoped_run_contract, verify_repository_head
    from .vibe_marketing_views import VibeMarketingRunControlView
    website = config.website_connection
    preview = (run.result or {}).get("live_preview") or {}
    review = {"status": "needs_user", "user_action": {"id": "review_setup", "label": "Review setup",
        "url": preview.get("url") or (run.result or {}).get("preview_url"), "run_id": run.run_id}}
    from . import website_setup_preview as setup_visual
    if setup_visual.required(run):
        return review if setup_visual.founder_preview(run, context.organization) else {"status": "pending"}
    if config.requires_review or preview_only:
        return review
    from .website_setup_owner_approval import requires_owner_click, approved_run_choice
    organization = getattr(context, "organization", None) or getattr(config, "organization", None)
    owner_click = requires_owner_click(organization)
    if owner_click and approved_run_choice(organization=organization, run=run) is not None and (
            _setup_left_approval(run) or _owner_approval_recent(organization)):
        # The owner already pressed "Add to my website" and their approval is
        # opening the setup pull request. When that approve never reached the
        # run (it is still awaiting approval), the review is offered again.
        return {"status": "pending"}
    from .website_hosted_build import enabled as hosted_enabled, current_scan_source
    from .website_setup_consent import valid as valid_consent
    from .website_goal import scope_matches, scope_for, mapping
    hosted = hosted_enabled(website)
    if hosted and goal is not None:
        if not valid_consent(goal) or not scope_matches(mapping(goal).get("scope"), scope_for(website, context.company.pk)):
            raise WebsiteAuthorityError("website_operation_changed", "Setup approval requires the original owner choices for this website.")
        if goal["consent"]["answers"]["publish_mode"] == "review":
            return review
    if hosted and current_scan_source(website) != mapping(run.run_request).get("expected_source_sha"):
        raise WebsiteAuthorityError("website_source_changed", "The setup source changed. Refresh its scan and preview before approval.")
    head = str((run.result or {}).get("branch_commit_sha") or "")
    base = _verified_setup_run_base(run, head, website, automatic_approval=True)
    if not base:
        if hosted and goal is not None and _setup_preview_proven_for_review(run, head):
            from .website_hosted_build import partial_environment
            if partial_environment(run, preview, head, website):
                error = WebsiteAuthorityError("prepare_no_progress", "The hosted build identity is incomplete. Trying the next articles strategy.", retryable=False)
                error.findings = [{"constraint": "incomplete_environment_identity"}]
                raise error
        if _setup_preview_proven_for_review(run, head) and not (hosted and goal is not None):
            return review
        raise WebsiteAuthorityError("setup_preview_verification_required", "Waiting for exact setup preview proof.", retryable=True)
    if owner_click:
        # The preview is proven. Only the owner's "Add to my website" approves
        # it; preparation never posts that approval itself.
        return review
    verify_repository_head(website, base)
    data = {**scoped_run_contract(run), "company_id": str(context.company.pk), "configuration_revision": website.configuration_version}
    request = SimpleNamespace(method="POST", user=user, data=data, query_params={}, headers={})
    response = VibeMarketingRunControlView().post(request, run.run_id, "approve")
    if response.status_code >= 400:
        raise WebsiteAuthorityError(response.data.get("code") or "setup_approval_unavailable",
            response.data.get("detail") or "Setup approval could not finish. It will retry automatically.",
            retryable=response.status_code >= 500 or response.status_code == 409)
    return {"status": "pending"}
