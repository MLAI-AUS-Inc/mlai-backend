"""Current-user continuation of one admitted Run, without changing its inputs."""
from .run_ownership import (
    BUDGET_KEY, SCOPE_FIELDS, WIRE_EXECUTION_KEY, WIRE_REQUEST_KEY,
    owner_receipt, require_event_execution, wire_identity,
)
from .website_contract import evidence_digest


def user_resume_payload(*, run, user, command_key, payload):
    """Add one durable execution grant after the caller's original action gates.

    A repository operation may already have issued its exact resume ticket.
    Otherwise an explicit stable command key identifies the single user
    intention, including after the HTTP acknowledgement is lost.
    """
    receipt = owner_receipt(run)
    if receipt is None or receipt["authority"].get("event_protocol") != 1:
        return payload
    from .article_publish_approval import effective_approval_state
    from founder_tools import startup_team
    from django.contrib.auth import get_user_model
    from .run_execution_control import (
        ExecutionControlDenied, append_execution_ticket, current_execution_request, require_current_principal,
    )
    from workflow_runs.models import ContentFactoryRun
    with startup_team._locked(run.organization) as (_, roster):
        locked = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        if (user is None or not get_user_model().objects.filter(pk=user.pk, is_active=True).exists()
                or roster and roster.get("frozen")
                or locked.status not in {"queued", "running", "failed", "blocked"}
                or effective_approval_state(locked) not in {"approved", "not_required"}):
            raise ExecutionControlDenied("execution_requires_review")
        if not (startup_team._owner(locked.organization) == user.pk
                or locked.workflow in startup_team.ARTICLE_WORKFLOWS and startup_team.enabled()
                and "write_articles" in startup_team._rights(user, locked.organization, roster)):
            raise ExecutionControlDenied("execution_permission_changed")
        require_current_principal(locked)
        ticket = payload.get(WIRE_EXECUTION_KEY)
        if ticket is not None:
            if not isinstance(ticket, dict):
                raise ExecutionControlDenied("execution_resume_ticket_unavailable")
            require_event_execution(locked, payload, generation=ticket.get("generation"), current=True)
            # The caller must forward the operation controller's freshly
            # authorized ticket, rather than append another generation.
            from .run_execution_control import CONTROL_KEY
            grants = (locked.result or {}).get(CONTROL_KEY, {}).get("grants", {})
            if not isinstance(grants, dict) or not any(isinstance(grant, dict) and grant.get("execution_id") == ticket["execution_id"]
                       and grant.get("command", {}).get("reason") == "operation_resume"
                       for grant in grants.values()):
                raise ExecutionControlDenied("execution_resume_ticket_unavailable")
        else:
            if type(command_key) is not str or not command_key.strip() or command_key != command_key.strip() or len(command_key) > 255:
                raise ExecutionControlDenied("execution_command_key_required")
            key = evidence_digest({"run_pk": locked.pk, "reason": "user_resume", "command_key": command_key})
            ticket = append_execution_ticket(locked, control_key=key, reason="user_resume")
        current = current_execution_request(locked)
        result = dict(payload)
        for field in (*SCOPE_FIELDS, "configuration_revision", "github_installation_id"):
            result.pop(field, None)
            if field in current:
                result[field] = current[field]
        result.update({WIRE_REQUEST_KEY: wire_identity(owner_receipt(locked)), WIRE_EXECUTION_KEY: ticket})
        result.pop(BUDGET_KEY, None)
        if BUDGET_KEY in current:
            result[BUDGET_KEY] = current[BUDGET_KEY]
        run.result = locked.result
        return result


def can_request_user_resume(run, *, user=None):
    """Read-only offer of an explicit request; CF still rechecks fresh budget.

    A current transient typed stop and a recent conservative budget observation
    are required. This does not assert producer readiness or issue a ticket.
    Legacy presentation continues to use its existing saved flag.
    """
    from .run_reconciliation import authoritative_run
    if not authoritative_run(run):
        return bool(getattr(run, "resume_available", False))
    from .run_ownership import EVENT_RESULT_KEY, current_execution_ticket
    from .run_execution_control import (CONTROL_KEY, require_control_budget,
        require_current_principal, validate_budget_observation)
    from .article_publish_approval import effective_approval_state
    from .website_failure_contract import load_registry
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime
    try:
        if run.status not in {"failed", "blocked"} or effective_approval_state(run) not in {"approved", "not_required"}:
            return False
        ticket = current_execution_ticket(run)
        projection = (run.result or {}).get(EVENT_RESULT_KEY, {}).get("projection", {})
        failure = projection.get("failure") or {}
        entry = load_registry()["by_code"].get(failure.get("code"))
        if (projection.get("execution_id") != ticket["execution_id"] or projection.get("status") != run.status
                or not entry or entry["failure_class"] != "transient" or entry["retry_policy"] != "retry_same_step"
                or failure.get("failure_class") != "transient" or failure.get("retryable") is not True):
            return False
        require_control_budget(run)
        observation = (run.result or {}).get(CONTROL_KEY, {}).get("budget_observation", {})
        at = parse_datetime(observation.get("observed_at", ""))
        if at is None or not timezone.is_aware(at) or not -1 <= (timezone.now() - at).total_seconds() <= 300:
            return False
        payload = observation.get("payload")
        validate_budget_observation(run, payload)
        if payload["uncertain_calls"] != 0:
            return False
        require_current_principal(run)
        if user is not None:
            from django.contrib.auth import get_user_model
            from founder_tools import startup_team
            if not get_user_model().objects.filter(pk=user.pk, is_active=True).exists():
                return False
            with startup_team._locked(run.organization) as (_, roster):
                if (roster and roster.get("frozen") or not (startup_team._owner(run.organization) == user.pk
                        or run.workflow in startup_team.ARTICLE_WORKFLOWS and startup_team.enabled()
                        and "write_articles" in startup_team._rights(user, run.organization, roster))):
                    return False
        return True
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
        return False


def failed_target_repair(run):
    """Identify a legacy paid draft whose automatic setup scan stopped before writing."""
    from .article_publication_evidence import mapping
    result = mapping(getattr(run, "result", None))
    request = mapping(getattr(run, "run_request", None))
    return (result.get("error_code") == "ARTICLE_SYSTEM_SETUP_REQUIRED"
            and result.get("precondition_status") == "precondition_failed"
            and result.get("blocking_reason_code") == "verified_target_required"
            and result.get("repair_status") == "failed" and result.get("next_action") == "retry_scan"
            and run.status == "blocked" and run.workflow in {"article_generation", "direct_generate", "confirmed_topic"}
            and request.get("delivery_mode") == "review_draft"
            and not request.get("first_article_goal_operation_id")
            and bool(request.get("roo_points_ledger_id")) and request.get("roo_points_billing_status") != "entitled"
            and owner_receipt(run) is None)


def original_draft_ready(run, *, config=None):
    """Check current local proof and the original payment before offering same-run Resume.

    Only the worker may turn the preflight block into a queued article, after
    rechecking the saved brief and the verified target against the current site.
    """
    from .activation import integration_evidence
    from .article_publication_evidence import mapping, refund_owns_charge, restart_reused_charge
    from .billing_lineage import original_article_spend_for_run
    from .models import OrganizationContentConfig
    from .no_delivery_refunds import points_receipt
    from .website_connections import contract_for
    from .website_contract import WebsiteAuthorityError
    from .website_operations import validate_operation

    if not failed_target_repair(run):
        return False
    request, result = run.run_request, run.result
    if (run.approval_state != "not_required" or result.get("retry_available") is not True
            or result.get("retryable") is False or mapping(result.get("failure")).get("retryable") is False
            or mapping(result.get("recovery")).get("state") == "pending"
            or request.get("roo_points_billing_status") != "charged"
            or request.get("pending_billing_refund") or result.get("reconciliation_refund_pending")
            or points_receipt(run).get("state") in {"refunded", "released", "captured"}
            or refund_owns_charge(run) or restart_reused_charge(run)):
        return False
    if config is None:
        config = OrganizationContentConfig.objects.select_related("website_connection__organization").filter(
            organization_id=run.organization_id).first()
    site = getattr(config, "website_connection", None)
    if (site is None or site.organization_id != run.organization_id or not request.get("expected_source_sha")
            or site.verified_sha != request["expected_source_sha"] or not config.default_publish_target_id
            or config.default_publish_target_id != request.get("connection_target_id")
            or any(request.get(key) != value for key, value in contract_for(site).items())):
        return False
    try:
        operation = validate_operation(site, request, draft_resume_id=run.run_id)
    except WebsiteAuthorityError:
        return False
    if (operation is None or operation.action != "workflow" or operation.state not in {"blocked", "running"}
            or operation.payload.get("run_id") != run.run_id or not integration_evidence(config)["verified"]):
        return False
    spend = original_article_spend_for_run(run)
    return spend is not None and not spend.service_refunds.exists()


def project_reverified_draft(run, *, config=None):
    """Point the existing setup notice at the original article without writing a worker status."""
    if not original_draft_ready(run, config=config):
        return run
    from copy import copy
    projected = copy(run)
    projected.resume_available = True
    projected.error = ""
    projected.result = {**run.result, "next_action": "resume_article", "requires_user_action": True,
                        "repair_error": "Your website is verified. Resume this draft at no extra cost."}
    return projected
