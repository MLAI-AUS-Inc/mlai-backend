"""Adopt one independently verified setup as a new founder-review child."""

import json
import re
from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from workflow_runs.models import ContentFactoryRun

from .staff_setup_recovery import target
from .stopped_replay import founder_context
from .website_connections import authority_guard, contract_for, verify_repository_head
from .website_contract import SHA_PATTERN, WebsiteAuthorityError
from .website_models import WebsiteConnectionOperation
from .website_operations import deletion_epoch, validate_operation


ACTION = "recover_verified_setup"
CLAIM = "hosted_setup_recovery_v1"
CHILD = "hosted_setup_child_v1"
PROOF = "hosted_setup_review_v1"
WORKFLOW = "article_system_setup"
STOP = "sandbox_authority_changed"
SESSION_EXPIRED = "sandbox_session_expired"
LEGACY_EXPIRY_MESSAGES = {"SDK session expired", "Articles directory scaffolding failed: SDK session expired"}
HASH_KEYS = {"candidate_sha256", "plan_sha256", "capture_sha256", "verifier_receipt_sha256"}
SCOPED_FIELDS = ("website_connection_id", "connection_generation", "repository_id", "branch", "app_root")
MAX_RECEIPT_BYTES = 16 * 1024

PROOF_REQUIRED_MESSAGE = "The verified setup needs an exact receipt with a private editor preview."
SCOPE_CHANGED_MESSAGE = "The verified setup cannot be restored under its saved website scope."


def holds(op):
    """An accepted recovery has its own child and must never start an ordinary retry."""
    claim = (op.receipt or {}).get(CLAIM)
    return isinstance(claim, dict) and claim.get("state") in {"reserved", "queued", "review", "stopped"}


def followable():
    return Q(state="needs_user", receipt__hosted_setup_recovery_v1__state="review") | Q(
        state="needs_attention", receipt__hosted_setup_recovery_v1__state="reserved")


def _snapshot(op, run_id):
    """Resolve the terminal run and its operation through current founder consent."""
    from .run_ownership import owner_receipt, user_stop_intent

    reason, founder = founder_context(op)
    if reason:
        raise _refusal(reason)
    site = op.connection
    if (not founder["user"].is_active or str(founder["user"].pk) != op.payload.get("requested_by_user_id")
            or str(founder["company"].pk) != op.payload.get("company_id")):
        raise WebsiteAuthorityError("website_operation_changed", SCOPE_CHANGED_MESSAGE)
    original = ContentFactoryRun.objects.filter(run_id=run_id, organization_id=site.organization_id,
        domain=site.organization.domain, github_repo=site.github_repo, workflow=WORKFLOW).first()
    if (original is None or original.status not in {"failed", "blocked"} or original.approval_state != "not_required"
            or original.resume_available or owner_receipt(original) is not None or user_stop_intent(original)):
        raise WebsiteAuthorityError("website_run_changed", SCOPE_CHANGED_MESSAGE)
    result, request = original.result or {}, original.run_request or {}
    binding = contract_for(site)
    source = request.get("expected_source_sha")
    expired = result.get("error_code") == SESSION_EXPIRED or (
        result.get("error_code") == STOP and original.error in LEGACY_EXPIRY_MESSAGES)
    if (not expired or not SHA_PATTERN.fullmatch(str(source or ""))
            or any(type(request.get(key)) is not type(binding[key]) or request[key] != binding[key] for key in SCOPED_FIELDS)
            or type(result.get("generation")) is not int or type(result.get("state_version")) is not int
            or request.get("deletion_epoch") != deletion_epoch(site)):
        raise WebsiteAuthorityError("website_operation_changed", SCOPE_CHANGED_MESSAGE)
    old = validate_operation(site, {**request, "run_id": original.run_id})
    if (old is None or old.action != "workflow" or old.state not in {"blocked", "failed"}
            or old.payload.get("workflow") != WORKFLOW or old.payload.get("run_id") != original.run_id
            or old.payload.get("expected_source_sha") != source):
        raise WebsiteAuthorityError("website_operation_changed", SCOPE_CHANGED_MESSAGE)
    scope = {**{key: binding[key] for key in SCOPED_FIELDS}, "deletion_epoch": deletion_epoch(site),
        "original_run_id": original.run_id, "original_generation": result["generation"],
        "original_state_version": result["state_version"], "original_website_operation_id": str(old.pk),
        "original_website_operation_attempt": old.payload.get("attempt", 1), "source_sha": source}
    return original, scope, founder


def _verified(proof, scope, original):
    required = scope.keys() | HASH_KEYS | {"version", "verification_verified", "editor_ready"}
    if (type(proof) is not dict or not required <= set(proof) <= required | {"legacy_source_v1"}
            or type(proof.get("version")) is not int or proof["version"] != 1
            or proof.get("verification_verified") is not True or proof.get("editor_ready") is not True
            or any(type(proof.get(key)) is not type(value) or proof[key] != value for key, value in scope.items())
            or any(type(proof.get(key)) is not str or not re.fullmatch(r"[0-9a-f]{64}", proof[key]) for key in HASH_KEYS)):
        raise WebsiteAuthorityError("setup_preview_verification_required", PROOF_REQUIRED_MESSAGE)
    if "legacy_source_v1" in proof:
        from .run_legacy_source import validate_legacy_source
        from .run_ownership import RunOwnershipConflict
        try:
            validate_legacy_source(original, proof["legacy_source_v1"])
        except RunOwnershipConflict as error:
            raise WebsiteAuthorityError("setup_preview_verification_required", PROOF_REQUIRED_MESSAGE) from error
    return proof


def _request(run_id, *, body=None):
    from . import vibe_marketing_views as views

    views.require_unlocked_remote_call()
    config = views._content_factory_remote_config()
    if not config["enabled"] or not config["api_key_configured"]:
        return None, {}
    url = f"{config['base_url']}/api/runs/{run_id}/verified-setup-recovery"
    try:
        with views.http_client.request("GET" if body is None else "POST", url, json=body,
                headers=views._content_factory_headers(), timeout=(3, 8), allow_redirects=False, stream=True) as response:
            data = bytearray()
            for chunk in response.iter_content(chunk_size=1024):
                data.extend(chunk)
                if len(data) > MAX_RECEIPT_BYTES:
                    return None, {}
            value = json.loads(data)
            return response.status_code, value if type(value) is dict else {}
    except (views.http_client.RequestException, ValueError):
        return None, {}


def _reserve(prepare, run_id, proof, *, by_user, key, note):
    """A stable exact child and its workflow lease are saved before any external call."""
    site = prepare.connection
    with authority_guard(contract_for(site), action="read") as current:
        prepare = WebsiteConnectionOperation.objects.select_for_update().get(pk=prepare.pk)
        original, scope, _ = _snapshot(prepare, run_id)
        _verified(proof, scope, original)
        saved = (prepare.receipt or {}).get(CLAIM)
        if saved is not None:
            if saved.get("proof") != proof:
                raise WebsiteAuthorityError("website_operation_changed", SCOPE_CHANGED_MESSAGE)
            return saved
        if (prepare.state not in {"stopped", "needs_attention"} or prepare.receipt.get("reason_code") not in {STOP, SESSION_EXPIRED}
                or prepare.receipt.get("current_step") != "setup" or target(prepare) != original.run_id
                or (prepare.receipt or {}).get("goal") or (prepare.receipt or {}).get("staff_setup_recovery_v1")):
            raise WebsiteAuthorityError("website_operation_changed", SCOPE_CHANGED_MESSAGE)
        child_id = str(uuid5(NAMESPACE_URL, f"mlai:verified-setup-recovery:{prepare.pk}:{run_id}"))
        request_key = f"verified-setup:{prepare.pk}:{run_id}"
        operation = WebsiteConnectionOperation.objects.create(connection=current, generation=current.generation,
            idempotency_key=request_key, action="workflow", state="running", payload={"workflow": WORKFLOW,
                "run_id": child_id, "client_request_id": request_key, "attempt": 1, "deletion_epoch": scope["deletion_epoch"],
                "expected_source_sha": scope["source_sha"], "repository_id": current.repository_id,
                "configuration_revision": current.configuration_version, "app_root": current.app_root, "branch": current.branch,
                "installation_id": current.installation_id})
        marker = {"version": 1, "run_id": child_id, "client_request_id": request_key, "operation_id": str(operation.pk),
            "operation_attempt": 1, "deletion_epoch": scope["deletion_epoch"], "original_run_id": original.run_id,
            "verifier_receipt_sha256": proof["verifier_receipt_sha256"]}
        operation.payload = {**operation.payload, CHILD: marker, "prepare_operation_id": str(prepare.pk)}
        operation.save(update_fields=["payload", "updated_at"])
        child_request = {**contract_for(current), **{name: marker[name] for name in ("run_id", "operation_id", "operation_attempt",
            "deletion_epoch", "client_request_id")}, "workflow": WORKFLOW, "expected_source_sha": scope["source_sha"],
            "configuration_revision": current.configuration_version, "source_setup_run_id": original.run_id, CHILD: marker}
        ContentFactoryRun.objects.create(run_id=child_id, organization=original.organization, workflow=WORKFLOW,
            domain=original.domain, github_repo=original.github_repo, slack_user_id=original.slack_user_id,
            status="queued", current_step="queued", approval_state="not_required", run_request=child_request)
        now = timezone.now()
        saved = {"state": "reserved", "proof": proof, "child": marker, "actor": str(by_user.pk), "key": key,
                 "at": now.isoformat(), "note": note, "configuration_revision": current.configuration_version}
        prepare.state, prepare.next_attempt_at = "pending", now + timedelta(minutes=2)
        prepare.receipt = {**prepare.receipt, CLAIM: saved, "status": "recovering_setup",
                           "message": "Waiting for confirmation of the verified setup preview.", "user_action": None}
        prepare.save(update_fields=["receipt", "state", "next_attempt_at", "updated_at"])
        return saved


def authorized_child(site, data):
    """Echo only the saved child marker through the existing service authorization boundary."""
    operation = validate_operation(site, data)
    payload = (operation.payload or {}) if operation else {}
    marker = payload.get(CHILD)
    if (type(marker) is not dict or operation.action != "workflow" or payload.get("workflow") != WORKFLOW
            or operation.state not in {"pending", "running"} or payload.get("configuration_revision") != site.configuration_version
            or marker.get("operation_id") != str(operation.pk)
            or marker.get("run_id") != data.get("run_id") or payload.get("expected_source_sha") != data.get("expected_source_sha")):
        raise WebsiteAuthorityError("website_operation_changed", SCOPE_CHANGED_MESSAGE)
    prepare = WebsiteConnectionOperation.objects.filter(connection=site, pk=payload.get("prepare_operation_id"),
        action="prepare", generation=site.generation).first()
    claim = ((prepare.receipt or {}).get(CLAIM) or {}) if prepare else {}
    if claim.get("child") != marker or claim.get("state") not in {"reserved", "queued"}:
        raise WebsiteAuthorityError("website_operation_changed", SCOPE_CHANGED_MESSAGE)
    original, scope, _ = _snapshot(prepare, marker["original_run_id"])
    _verified(claim.get("proof"), scope, original)
    return marker


def _set_review_child(prepare, child_id):
    prepare.receipt.update(child_run_id=child_id, setup_run_id=child_id, last_child_run_id=child_id, reason_code="")


def _link(prepare, marker):
    with authority_guard(contract_for(prepare.connection), action="read") as site:
        prepare = WebsiteConnectionOperation.objects.select_for_update().get(pk=prepare.pk)
        saved = (prepare.receipt or {}).get(CLAIM) or {}
        if saved.get("child") != marker:
            raise WebsiteAuthorityError("website_operation_changed", SCOPE_CHANGED_MESSAGE)
        if saved["state"] != "reserved":
            return
        authorized_child(site, {**contract_for(site), **marker,
            "expected_source_sha": saved["proof"]["source_sha"]})
        child = marker["run_id"]
        saved["state"] = "queued"
        prepare.state, prepare.next_attempt_at = "pending", timezone.now()
        _set_review_child(prepare, child)
        prepare.receipt.update(status="recovering_setup", user_action=None,
            message="Preparing the verified website preview for your review.")
        prepare.save(update_fields=["receipt", "state", "next_attempt_at", "updated_at"])


def execute(prepare, *, data, by_user, key):
    from . import staff_operation_actions as staff

    run_id, now = data["runId"], timezone.now()
    before = staff.snapshot(prepare)
    note = data["note"][:staff.NOTE_LIMIT]
    try:
        original, scope, _ = _snapshot(prepare, run_id)
        verify_repository_head(prepare.connection, scope["source_sha"])
        code, proof = _request(original.run_id)
        if code != 200:
            raise WebsiteAuthorityError("setup_preview_verification_required", PROOF_REQUIRED_MESSAGE)
        saved = _reserve(prepare, run_id, _verified(proof, scope, original), by_user=by_user, key=key, note=note)
        marker = saved["child"]
        ack = {field: marker[field] for field in ("run_id", "client_request_id", "verifier_receipt_sha256")}
        ack.update(setup_run_id=marker["run_id"], source_setup_run_id=run_id)
        if saved["state"] == "reserved":
            body = {**contract_for(prepare.connection), **marker, "requested_run_id": marker["run_id"],
                "expected_source_sha": scope["source_sha"], "configuration_revision": saved["configuration_revision"],
                "mode": "verify_only", PROOF: proof, CHILD: marker}
            code, response = _request(run_id, body=body)
            confirmed = code == 202 and all(response.get(field) == value for field, value in ack.items())
            if confirmed:
                _link(prepare, marker)
        else:
            confirmed = saved["state"] in {"queued", "review", "founder_approved"}
        result = {"status": "done" if confirmed else "pending",
            "detail": "The verified preview is queued." if confirmed else "The verified preview handoff is held for confirmation.",
            "receipt": {"operationId": str(prepare.pk), "runId": marker["run_id"]}}
    except WebsiteAuthorityError as error:
        result = {"status": "refused", "reason": error.code, "detail": "The exact verified setup could not be restored."}
    prepare.refresh_from_db()
    staff._audit(prepare.pk, {"action": ACTION, "at": now.isoformat(), "by_user_id": by_user.pk, "idempotency_key": key,
        "run_id": run_id, "note": note, "before": before, "after": staff.snapshot(prepare), "outcome": result["status"],
        **({"reason": result["reason"]} if "reason" in result else {})})
    return result


def follow(prepare, *, now):
    """Follow the reserved child without falling through to another setup or article dispatch."""
    from .website_prepare import _persist_prepare_state, _setup_owner_action

    claim = prepare.receipt[CLAIM]
    marker = claim["child"]
    try:
        original, scope, _ = _snapshot(prepare, marker["original_run_id"])
        _verified(claim["proof"], scope, original)
        if claim["configuration_revision"] != prepare.connection.configuration_version:
            raise WebsiteAuthorityError("website_operation_changed", SCOPE_CHANGED_MESSAGE)
    except WebsiteAuthorityError:
        claim["state"] = "stopped"
        prepare.state, prepare.next_attempt_at = "needs_attention", None
        prepare.receipt.update(status="needs_attention", message="The selected website changed during review recovery.", user_action=None)
        return _persist_prepare_state(prepare, now=now)
    child = ContentFactoryRun.objects.filter(run_id=marker["run_id"],
        organization_id=prepare.connection.organization_id, workflow=WORKFLOW).first()
    same = child is not None and (child.run_request or {}).get(CHILD) == marker
    origin = child
    if same:
        from .website_verified_setup_publication import latest_review_child
        child = latest_review_child(prepare.connection, child)
    setup = ((child.result or {}).get("article_system_setup") or {}) if same else {}
    owner_action = None
    if child is not origin or setup.get("source_setup_run_id") == marker["original_run_id"]:
        owner_action = _setup_owner_action(child, setup, prepare.connection)
    if same and claim["state"] == "review" and child.approval_state == "approved":
        _set_review_child(prepare, child.run_id)
        claim["state"] = "founder_approved"
        prepare.state, prepare.next_attempt_at = "pending", now
    elif not same or child.status in {"failed", "cancelled", "denied", "blocked"}:
        claim["state"] = "stopped"
        prepare.state, prepare.next_attempt_at = "needs_attention", None
        prepare.receipt.update(status="needs_attention", message="The verified setup review needs attention.", user_action=None)
    elif owner_action and not owner_action.get("integration_pending") and child.approval_state == "approval_required":
        claim["state"] = "review"
        _set_review_child(prepare, child.run_id)
        prepare.state, prepare.next_attempt_at = "needs_user", now + timedelta(minutes=2)
        prepare.receipt.update(status="needs_you", message="Review the articles setup.", user_action=owner_action)
    elif claim["state"] == "reserved" and now >= parse_datetime(claim["at"]) + timedelta(minutes=15):
        prepare.state, prepare.next_attempt_at = "needs_attention", now + timedelta(hours=1)
        prepare.receipt.update(status="needs_attention", message="Waiting for confirmation of the verified setup preview.", user_action=None)
    else:
        prepare.state, prepare.next_attempt_at = "pending", now + timedelta(minutes=2)
    return _persist_prepare_state(prepare, now=now)
