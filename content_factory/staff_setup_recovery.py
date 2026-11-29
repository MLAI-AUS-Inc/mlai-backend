"""One staff-authorized continuation of a proven interrupted, unspent website setup."""

from dataclasses import dataclass
from datetime import timedelta
import logging
import re
from types import SimpleNamespace

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils.dateparse import parse_datetime
from django.utils import timezone

from . import setup_authorization_incident as incidents
from .website_models import WebsiteConnection, WebsiteConnectionOperation
from workflow_runs.models import ContentFactoryRun


ACTION = "resume_setup_run"
CLAIM = "staff_setup_recovery_v1"
ERROR = "CONNECTION_AUTHORIZATION_FAILED"
STEP = "refresh_repo_auth"
WATCHED = {"awaiting_confirmation", "resumed", "unconfirmed", "review"}


@dataclass
class Dispatch:
    """A private in-process receipt for the normal guarded owner's resume transport."""

    digest: str
    original_attempt: int
    submitted: bool = False
    accepted: bool = False
    refused: bool = False

    def wire(self):
        return {"version": 1, "evidence_sha256": self.digest}


def followable():
    """Continue observing a review or a late receipt without authorizing another dispatch."""
    return Q(action="prepare", state="needs_user", receipt__staff_setup_recovery_v1__state="review") | Q(
        action="prepare", state="needs_attention", receipt__staff_setup_recovery_v1__state="unconfirmed"
    )


def retains_child(op):
    """Ordinary retries and push wakeups cannot displace an unresolved same-run recovery."""
    claim = (op.receipt or {}).get(CLAIM)
    return isinstance(claim, dict) and claim.get("state") in WATCHED


def target(op):
    receipt = op.receipt or {}
    value = receipt.get("child_run_id")
    return (
        value if value and value == receipt.get("setup_run_id") == receipt.get("last_child_run_id") else None
    )


def eligible(op, wanted=None):
    """Local offer. The separate protected worker evidence check runs only on a staff POST."""
    from .stopped_replay import founder_context
    from .website_goal_runner import owns_goal
    from .website_operations import deletion_epoch
    from .run_ownership import owner_receipt

    receipt = op.receipt or {}
    if CLAIM in receipt:
        return "recovery_already_claimed", None, None, {}
    if (
        op.state not in {"stopped", "needs_attention"}
        or receipt.get("reason_code") != ERROR
        or receipt.get("current_step") != "setup"
        or owns_goal(op)
    ):
        return "not_a_stopped_setup_authorization", None, None, {}
    reason, founder = founder_context(op)
    if reason:
        return reason, None, None, {}
    from .website_prepare_setup_cap import dispatched

    run_id = target(op)
    if (
        not run_id
        or run_id not in dispatched(op)
        or (wanted is not None and run_id != wanted)
        or str(founder["user"].pk) != str(op.payload.get("requested_by_user_id"))
        or str(founder["company"].pk) != str(op.payload.get("company_id"))
        or not founder["user"].is_active
    ):
        return "setup_recovery_scope_changed", None, None, {}
    run = ContentFactoryRun.objects.filter(
        organization_id=op.connection.organization_id, run_id=run_id
    ).first()
    if (
        not run
        or run.workflow != "article_system_setup"
        or run.status not in {"failed", "blocked"}
        or run.current_step != STEP
        or (run.result or {}).get("error_code") != ERROR
        or owner_receipt(run)
    ):
        return "setup_recovery_run_changed", None, None, {}
    from .failure_policy_engine import settled_without_delivery

    req = run.run_request or {}
    if (
        req.get("roo_points_authorized") is not True
        or req.get("roo_points_action") != "article_system_setup"
        or req.get("roo_points_billing_status") != "free"
        or type(req.get("roo_points_required")) is not int
        or type(req.get("roo_points_cost")) is not int
        or req["roo_points_required"] != 0
        or req["roo_points_cost"] != 0
        or settled_without_delivery(run)
    ):
        return "original_setup_billing_required", None, None, {}
    try:
        workflow = WebsiteConnectionOperation.objects.filter(
            pk=req.get("operation_id"),
            connection=op.connection,
            generation=op.generation,
            action="workflow",
            state="blocked",
        ).first()
    except (ValueError, ValidationError):
        return "setup_recovery_scope_changed", None, None, {}
    from .failure_policy_engine import pull_request_cap_reached

    if pull_request_cap_reached(op.connection.organization):
        return "pull_request_cap", None, None, {}
    evidence = (workflow.receipt or {}).get(incidents.INCIDENT) if workflow else None
    if (
        not isinstance(evidence, dict)
        or not incidents.incident_scope(evidence, workflow, run)
        or deletion_epoch(op.connection) != evidence["deletion_epoch"]
        or (op.connection.verified_sha and op.connection.verified_sha != evidence["source_sha"])
    ):
        return "verified_authorization_incident_required", None, None, {}
    return "", run, evidence, founder


def fetch_evidence(run, *, observation=False):
    from .vibe_marketing_views import _content_factory_headers, _content_factory_remote_config, http_client

    remote = _content_factory_remote_config()
    if not remote["enabled"] or not remote["api_key_configured"]:
        return {}
    try:
        endpoint = "staff-setup-recovery" if observation else "setup-recovery-evidence"
        response = http_client.get(
            f"{remote['base_url']}/api/runs/{run.run_id}/{endpoint}",
            headers=_content_factory_headers(),
            timeout=(3, 10),
            allow_redirects=False,
        )
        if response.status_code == 200:
            result = response.json()
            if isinstance(result, dict):
                return result
    except (http_client.exceptions.RequestException, ValueError):
        pass
    return {}


def matches(evidence, incident, run):
    if not isinstance(evidence, dict):
        return False
    required = {
        "version": 1,
        "workflow": "article_system_setup",
        "failed_step": STEP,
        "error_code": ERROR,
        "pre_spend": True,
        "lease_released": True,
        **{
            k: incident[k]
            for k in (
                "connection_id",
                "connection_generation",
                "repository_id",
                "operation_id",
                "operation_attempt",
                "deletion_epoch",
                "run_id",
                "source_sha",
            )
        },
    }
    return (
        all(type(evidence.get(k)) is type(v) and evidence[k] == v for k, v in required.items())
        and type(evidence.get("state_version")) is int
        and evidence["state_version"] > 0
        and evidence["state_version"] == (run.result or {}).get("state_version")
        and type(evidence.get("generation")) is int
        and evidence["generation"] == (run.result or {}).get("generation")
        and isinstance(evidence.get("evidence_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", evidence["evidence_sha256"]) is not None
    )


def _response(claim):
    state = claim["state"]
    if state in {"unconfirmed", "stopped", "refused", "scope_changed"}:
        status, detail = "refused", "The setup recovery is held. Review the original run."
    elif state == "awaiting_confirmation":
        status, detail = "pending", "Waiting for confirmation from the original setup run."
    else:
        status, detail = "done", "The original setup resumed."
    return {
        "status": status,
        "detail": detail,
        **({"reason": claim.get("reason", "setup_recovery_held")} if status == "refused" else {}),
        "receipt": {"operationId": claim["prepare_id"], "runId": claim["run_id"], "state": state},
    }


def execute(op, *, data, by_user, key):
    from . import staff_operation_actions as staff
    from .vibe_marketing_views import VibeMarketingRunControlView
    from .website_connections import scoped_run_contract

    now = timezone.now()
    wanted = data["runId"]
    before = staff.snapshot(op)
    entry = {
        "action": ACTION,
        "at": now.isoformat(),
        "by_user_id": by_user.pk,
        "idempotency_key": key,
        "run_id": wanted,
        "note": data["note"][: staff.NOTE_LIMIT],
        "before": before,
    }

    def refuse(reason):
        staff._audit(op.pk, {**entry, "outcome": "refused", "reason": reason, "after": before})
        return {
            "status": "refused",
            "reason": reason,
            "detail": "The original setup could not be verified for recovery.",
        }

    old = (op.receipt or {}).get(CLAIM)
    if old:
        return _response(old) if old["run_id"] == wanted else refuse("setup_recovery_scope_changed")
    reason, run, incident, _ = eligible(op, wanted)
    if reason:
        return refuse(reason)
    proof = fetch_evidence(run)
    if not matches(proof, incident, run):
        return refuse("pre_spend_evidence_required")
    # The database claim survives process loss and cache expiry. It applies to the original
    # failure regardless of staff actor or key. Nothing re-sends a claimed dispatch.
    with transaction.atomic():
        # Normal prepare reentry holds the connection while it saves this same parent receipt.
        WebsiteConnection.objects.select_for_update().only("pk").get(pk=op.connection_id)
        current = (
            WebsiteConnectionOperation.objects.select_for_update(of=("self",))
            .select_related("connection__organization", "connection__authorized_by")
            .get(pk=op.pk)
        )
        old = (current.receipt or {}).get(CLAIM)
        if old:
            return _response(old) if old["run_id"] == wanted else refuse("setup_recovery_scope_changed")
        reason, run, incident, founder = eligible(current, wanted)
        if reason or not matches(proof, incident, run):
            return refuse(reason or "pre_spend_evidence_required")
        claim = {
            "prepare_id": str(op.pk),
            "run_id": run.run_id,
            "workflow_operation": incident["operation_id"],
            "source_sha": incident["source_sha"],
            "operation_attempt": incident["operation_attempt"],
            "generation": proof["generation"],
            "state_version": proof["state_version"],
            "evidence_sha256": proof["evidence_sha256"],
            "incident_sha256": incident["capture_sha256"],
            "deletion_epoch": incident["deletion_epoch"],
            "confirm_by": (now + timedelta(minutes=15)).isoformat(),
            "actor": str(by_user.pk),
            "key": key,
            "at": now.isoformat(),
            "state": "awaiting_confirmation",
        }
        current.state, current.next_attempt_at = "pending", now + timedelta(minutes=1)
        current.receipt = {
            **current.receipt,
            CLAIM: claim,
            "status": "recovering_setup",
            "user_action": None,
            "message": "Waiting for confirmation from the original setup run.",
        }
        current.save(update_fields=["state", "receipt", "next_attempt_at", "updated_at"])
        staff._audit(op.pk, {**entry, "outcome": "claimed", "after": staff.snapshot(current)})
    # Enter through the normal, founder-scoped view. Its consent, admission, billing and
    # next-operation-attempt checks still apply. Do not interpret an HTTP 200 as delivery.
    dispatch = Dispatch(proof["evidence_sha256"], incident["operation_attempt"])
    request = SimpleNamespace(
        method="POST",
        user=founder["user"],
        META={},
        query_params={},
        headers={},
        data={**scoped_run_contract(run), "company_id": str(founder["company"].pk)},
        staff_setup_recovery=dispatch,
    )
    try:
        response = VibeMarketingRunControlView().post(request, run_id=run.run_id, action="resume")
        if not dispatch.submitted and isinstance(response.status_code, int):
            dispatch.refused = True
    except Exception:
        # A lost response cannot distinguish an enqueued task from an unsubmitted one.
        # The durable claim is reconciled using the run's next generation in both cases.
        logging.getLogger(__name__).warning("staff_setup_recovery_ack_unknown run=%s", run.run_id)
    if dispatch.accepted or dispatch.refused:
        with transaction.atomic():
            current = WebsiteConnectionOperation.objects.select_for_update().get(pk=op.pk)
            saved = current.receipt.get(CLAIM)
            if saved and saved["key"] == key and saved["state"] == "awaiting_confirmation":
                saved["state"] = "resumed" if dispatch.accepted else "refused"
                if dispatch.refused:
                    saved["reason"] = "setup_recovery_refused"
                    current.state, current.next_attempt_at = "needs_attention", None
                    current.receipt.update(
                        status="needs_attention",
                        message="The original setup recovery was refused.",
                        reason_code="prepare_no_progress",
                        user_action={"id": "open_run", "run_id": run.run_id, "label": "Open setup run"},
                    )
                current.save(update_fields=["state", "next_attempt_at", "receipt", "updated_at"])
                staff._audit(op.pk, {**entry, "outcome": saved["state"], "after": staff.snapshot(current)})
            if saved:
                claim = saved
    return _response(claim)


def follow(op, *, now):
    """The normal prepare sweep follows this exact child; a lost acknowledgement creates no new work."""
    from .website_prepare import _persist_prepare_state, _setup_owner_action

    c = op.receipt[CLAIM]
    run = ContentFactoryRun.objects.filter(
        run_id=c["run_id"], organization_id=op.connection.organization_id
    ).first()
    from .stopped_replay import founder_context
    from .website_operations import deletion_epoch

    owner_reason, founder = founder_context(op)
    req = (run.run_request or {}) if run else {}
    same = (
        not owner_reason
        and founder["user"].is_active
        and str(founder["user"].pk) == str(op.payload.get("requested_by_user_id"))
        and str(founder["company"].pk) == str(op.payload.get("company_id"))
        and target(op) == c["run_id"]
        and run
        and run.workflow == "article_system_setup"
        and str(req.get("website_connection_id")) == str(op.connection_id)
        and req.get("connection_generation") == op.generation
        and req.get("repository_id") == op.connection.repository_id
        and req.get("deletion_epoch") == deletion_epoch(op.connection) == c["deletion_epoch"]
        and req.get("operation_id") == c["workflow_operation"]
        and req.get("expected_source_sha") == c["source_sha"]
    )

    def hold(state, reason, check_again=None):
        c["state"], c["reason"] = state, reason
        op.state, op.next_attempt_at = "needs_attention", check_again
        op.receipt.update(
            status="needs_attention",
            reason_code="prepare_no_progress",
            message="The original setup recovery needs attention.",
            user_action={"id": "open_run", "run_id": c["run_id"], "label": "Open setup run"},
        )

    if not same:
        hold("scope_changed", "setup_recovery_scope_changed")
        return _persist_prepare_state(op, now=now)
    observed = fetch_evidence(run, observation=True)
    observed = observed if isinstance(observed, dict) else {}
    generation = observed.get("generation")
    marker = observed.get(CLAIM)
    confirmed = (
        isinstance(marker, dict)
        and type(marker.get("version")) is int
        and marker == {"version": 1, "evidence_sha256": c["evidence_sha256"]}
        and type(observed.get("state_version")) is int
        and observed["state_version"] > c["state_version"]
        and observed.get("run_id") == run.run_id
        and observed.get("workflow") == run.workflow
        and type(generation) is int
        and generation == c["generation"] + 1
        and req.get("operation_attempt") == c["operation_attempt"] + 1
    )
    op.state, op.next_attempt_at = "pending", now + timedelta(minutes=2)
    if not confirmed:
        if now >= parse_datetime(c["confirm_by"]):
            hold("unconfirmed", "setup_recovery_unconfirmed", now + timedelta(hours=1))
        return _persist_prepare_state(op, now=now)

    c["confirm_by"] = (now + timedelta(minutes=15)).isoformat()
    c["observed_generation"] = generation
    c["observed_state_version"] = observed["state_version"]
    c["observed_at"] = now.isoformat()
    status = observed.get("status")
    result = observed.get("result") if isinstance(observed.get("result"), dict) else {}
    setup = result.get("article_system_setup") if isinstance(result.get("article_system_setup"), dict) else {}
    from .vibe_marketing_views import _pull_request_number_from_run, _pull_request_url_from_run

    same_pr = (
        bool(setup.get("pr_url"))
        and setup.get("pr_url") == _pull_request_url_from_run(run)
        and type(setup.get("pr_number")) is int
        and setup["pr_number"] == _pull_request_number_from_run(run)
    )
    provider = (run.result or {}).get("article_system_setup") or {}
    provider_merge = (
        provider.get("merge_status")
        if same_pr and isinstance(provider, dict) and provider.get("setup_run_id") == run.run_id
        else None
    )
    github_merged = (
        provider_merge == "merged"
        and run.status == "completed"
        and run.current_step == "merged"
        and run.approval_state == "approved"
    )
    action = _setup_owner_action(run, setup, op.connection)
    if action:
        action["url"] = setup.get("pr_url")
        if "pr_number" in action:
            action["pr_number"] = setup.get("pr_number")
    if (
        (provider_merge == "pr_closed" and run.current_step == "pr_closed")
        or status in {"failed", "blocked", "cancelled", "denied"}
        or setup.get("merge_status") in {"pr_closed", "closed"}
    ):
        hold("stopped", "recovered_setup_stopped")
    elif github_merged or (
        status == "completed"
        and (result.get("merge_status") == "merged" or setup.get("merge_status") == "merged")
    ):
        c["state"] = "completed"
        op.state, op.next_attempt_at = "completed", None
        op.receipt.update(
            status="setup_merged",
            reason_code="",
            current_step="merge",
            merged_setup_run_id=run.run_id,
            message="The reviewed setup pull request was merged.",
            user_action=None,
        )
    elif action or status in {"awaiting_approval", "needs_approval", "completed"}:
        c["state"] = "review"
        op.state = "needs_user"
        op.receipt.update(
            status="needs_you",
            reason_code="",
            message="Review the original articles setup.",
            user_action=action or {"id": "review_setup", "run_id": run.run_id, "label": "Review setup"},
        )
    else:
        c["state"] = "resumed"
        op.receipt.update(
            status="working",
            reason_code="",
            message="The original articles setup is running.",
            user_action=None,
        )
    return _persist_prepare_state(op, now=now)
