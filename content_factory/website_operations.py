"""Versioned operation fences using the existing durable operation envelope."""

import re
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from .system_stopped_runs import raise_site
from .website_contract import WebsiteAuthorityError, connection_contract, evidence_digest
from .website_models import WebsiteConnectionOperation


OPERATION_FIELDS = ("operation_id", "operation_attempt", "deletion_epoch")
TERMINAL_WORKFLOW_STATES = {"completed", "failed", "blocked", "cancelled", "denied"}


def _workflow_state(status):
    return status if status in TERMINAL_WORKFLOW_STATES else "running"


def workflow_operation_state(run):
    """Keep an article operation active while its linked setup repair is pending.

    The article stays blocked for the reader. Its scan/setup children share the
    original operation fence and must finish before that operation is terminal.
    This projection never reopens an already terminal operation.
    """
    result = run.result if isinstance(run.result, dict) else {}
    # Worker snapshots may carry a structured repair_status; only a status name
    # can mark a pending repair, and the callback must not fail on the shape.
    repair_status = result.get("repair_status")
    pending_repair = isinstance(repair_status, str) and repair_status in {
        "queued", "running", "setup_queued", "awaiting_approval",
        "awaiting_confirmation", "awaiting_merge",
    }
    child_id = result.get("scan_run_id") or result.get("repair_run_id")
    if (run.status == "blocked" and getattr(run, "workflow", "") in {"article_generation", "direct_generate", "confirmed_topic"}
            and result.get("precondition_status") == "precondition_failed"
            and pending_repair and isinstance(child_id, str) and child_id and child_id != run.run_id):
        return "running"
    return _workflow_state(run.status)


def deletion_epoch(connection):
    """Return the retained erasure watermark; reconnect never resets it."""
    return max((int(row.get("deletion_epoch", 0)) for row in (connection.blockers or []) if isinstance(row, dict)), default=0)


# The row that stores the deletion epoch above. It is bookkeeping every
# operation and worker proof compares, never something blocking the website.
DELETION_EPOCH_BLOCKER = "website_data_deleted"


def staff_visible_blockers(blockers):
    """A connection's blockers for staff views, without the deletion-epoch storage row."""
    return [row for row in (blockers if isinstance(blockers, list) else [])
        if not (isinstance(row, dict) and row.get("code") == DELETION_EPOCH_BLOCKER)]


def _approved_publish_child_continuation(connection, operation, run):
    """Recognize an explicitly approved child without reopening its source operation."""
    from workflow_runs.models import ContentFactoryRun
    from .article_publish_approval import article_publish_approval_receipt_matches
    if (run is None or operation.state != "completed" or getattr(operation, "action", None) != "workflow"
            or getattr(run, "workflow", None) not in {"article_generation", "direct_generate", "confirmed_topic"}):
        return False
    request = run.run_request or {}
    source_id = request.get("source_run_id")
    if (not source_id or source_id == run.run_id or source_id != operation.payload.get("run_id")
            or request.get("delivery_mode") != "publish_code" or request.get("delivery_mode_confirmed") is not True):
        return False
    source = ContentFactoryRun.objects.filter(run_id=source_id, organization_id=connection.organization_id).first()
    if (source is None or source.workflow not in {"article_generation", "direct_generate", "confirmed_topic"}
            or source.status != "completed" or not article_publish_approval_receipt_matches(source)):
        return False
    source_request = source.run_request or {}
    source_result = source.result or {}
    source_contract = connection_contract(source_request)
    known_child = source_result.get("publish_child_run_id") or source_result.get("promoted_publish_job_id")
    return bool(
        known_child == run.run_id and run.organization_id == source.organization_id
        and run.github_repo == source.github_repo == connection.github_repo
        and (source_request.get("delivery_mode") == "review_draft"
            or source_request.get("delivery_mode")=="publish_code" and source_request.get("first_article_goal_operation_id"))
        and source_request.get("delivery_mode_confirmed") is True
        and source_request.get("operation_id") == str(operation.pk)
        and source_request.get("operation_attempt") == operation.payload.get("attempt", 1)
        and source_request.get("deletion_epoch", 0) == deletion_epoch(connection)
        and source_contract.get("website_connection_id") == str(connection.pk)
        and source_contract.get("connection_generation") == connection.generation
        and bool(source_request.get("expected_source_sha"))
        and connection_contract(request) == source_contract
        and all(request.get(key) == source_request.get(key) for key in (*OPERATION_FIELDS, "expected_source_sha"))
    )


def _retired_repair_attempt(run, op, attempt):
    """Recognize one older scan retry that consumed the original draft's attempt.

    Only a server-side draft resume can ask for this check. No callback,
    worker request or new article may adopt the out-of-date attempt.
    """
    from workflow_runs.models import ContentFactoryRun
    from .run_user_resume import failed_target_repair

    if (not run or not failed_target_repair(run) or op.action != "workflow" or op.state != "running"
            or op.payload.get("run_id") != run.run_id or op.payload.get("resume_pending") is not True
            or op.payload.get("attempt") != attempt + 1 or op.receipt.get("remote_outcome_unknown") is not False
            or op.receipt.get("repository_modified")):
        return False
    scan_id = run.result.get("scan_run_id")
    if not scan_id or run.result.get("repair_run_id") != scan_id:
        return False
    request = run.run_request
    scan = ContentFactoryRun.objects.filter(run_id=scan_id, workflow="repo_scan",
        organization_id=run.organization_id, domain=run.domain, github_repo=run.github_repo,
        status__in=("cancelled", "failed")).first()
    child = scan.run_request if scan else {}
    return bool(child and child.get("scan_purpose") == "setup_repair"
        and child.get("blocked_article_run_ids") == [run.run_id]
        and child.get("scaffold_if_missing") is False and child.get("auto_setup_preview") is False
        and child.get("operation_attempt") == attempt + 1
        and all(child.get(k) == request.get(k) for k in (
            "operation_id", "deletion_epoch", "website_connection_id", "connection_generation",
            "repository_id", "connection_target_id", "github_repo", "domain")))


_CHECK_READ_REQUIRED = frozenset({"action", "domain", "github_repo", "repository_id", "website_connection_id",
                                  "connection_generation", "expected_source_sha", *OPERATION_FIELDS})
_CHECK_READ_FIELDS = _CHECK_READ_REQUIRED | {"connection_target_id", "permission_mode", "permission_profile",
                                            "app_root", "branch"}


def plain_recovery_read(payload, *, token=False):
    """Accept only the independent verifier's plain read grammar, never a run or reservation.

    Inspect the original query before flattening it. In particular, job_id
    aliases run_id and neither belongs to this short-lived operation. The
    second credential check also carries the server's branch and app root.
    """
    return (_CHECK_READ_REQUIRED <= payload.keys() <= _CHECK_READ_FIELDS
            and (not hasattr(payload, "getlist") or all(len(payload.getlist(k)) == 1 for k in payload))
            and payload.get("action") == "read"
            and payload.get("permission_mode", None if token else "read") == "read"
            and payload.get("permission_profile", "repository") == "repository")


def validate_operation(connection, payload, *, worker_cleanup=False, restoration=False, cancellation=False,
                       cancellation_receipt=False, draft_resume_id=None, recovery_read=False):
    """Deny cancelled/deleted work, including legacy callbacks with a run ID."""
    from workflow_runs.models import ContentFactoryRun
    run = None
    run_id = str(payload.get("run_id") or payload.get("job_id") or "")
    if run_id and not worker_cleanup and not restoration and not cancellation and not cancellation_receipt:
        run = ContentFactoryRun.objects.filter(run_id=run_id).first()
        if run and (run.organization_id != connection.organization_id or run.status in {"cancelled", "denied"}):
            raise WebsiteAuthorityError("website_operation_cancelled", "This operation was cancelled or belongs to another company.")
        from .run_ownership import owner_receipt
        if run and owner_receipt(run) is not None:
            from .run_execution_control import current_execution_request
            saved = current_execution_request(run)
        else:
            saved = (run.run_request or {}) if run else {}
        for key in OPERATION_FIELDS:
            if key in saved and key in payload and str(saved[key]) != str(payload[key]):
                raise WebsiteAuthorityError("website_operation_changed", "The operation identity changed.")
        payload = {**saved, **payload}
    identifier = payload.get("operation_id")
    if not identifier:
        if worker_cleanup or restoration or cancellation or cancellation_receipt or (deletion_epoch(connection) and run_id):
            raise WebsiteAuthorityError("website_operation_required", "A current operation identity is required after removal.")
        return None
    try:
        identifier = UUID(str(identifier))
    except (ValueError, TypeError, AttributeError) as exc:
        raise WebsiteAuthorityError("invalid_operation_id", "A valid operation ID is required.") from exc
    op = connection.operations.filter(pk=identifier).first()
    if op is None:
        raise WebsiteAuthorityError("website_operation_changed", "The operation does not belong to this website.")
    if op.action == "remove-articles" and not restoration:
        raise WebsiteAuthorityError("website_operation_changed", "This approval only covers the reviewed removal.")
    if op.action == "article-recheck":
        from .article_recovery_checks import permits_read
        if (recovery_read is True and not (worker_cleanup or restoration or cancellation or cancellation_receipt
                                         or draft_resume_id or run_id)
                and plain_recovery_read(payload)
                and str(payload["operation_id"]) == str(op.pk)
                and str(payload["website_connection_id"]) == str(connection.pk)
                and str(payload["connection_generation"]) == str(connection.generation)
                and str(payload["repository_id"]) == str(connection.repository_id)
                and payload["github_repo"] == connection.github_repo
                and payload["domain"] == connection.organization.domain
                and payload.get("branch", connection.branch) == connection.branch
                and payload.get("app_root", connection.app_root) == connection.app_root
                and permits_read(connection, op, payload)):
            return op
        raise WebsiteAuthorityError("website_operation_changed", "This operation only checks the original website.")
    if op.action in {"saved-preview-recovery","preview-review-observation"}:
        raise WebsiteAuthorityError("website_operation_changed", "This operation only restores a read-only saved preview.")
    if op.action == "reviewed-article-pr":
        raise WebsiteAuthorityError("website_operation_changed", "This approval only stages the reviewed article pull request.")
    parent_id=op.payload.get("first_article_goal_operation_id")
    if parent_id and not (worker_cleanup or restoration or cancellation or cancellation_receipt):
        from . import website_goal as goals
        from .website_setup_consent import valid as valid_consent
        parent=connection.operations.filter(pk=parent_id,action="prepare",generation=connection.generation).first()
        goal=goals.mapping(getattr(parent,"receipt",None)).get("goal")
        current_scope=goals.scope_for(connection,goals.mapping(getattr(parent,"payload",None)).get("company_id"))
        latest=connection.operations.filter(action="prepare",generation=connection.generation).order_by("-created_at","-pk").first()
        if (parent is None or latest is None or latest.pk!=parent.pk or parent.state not in {"pending","running","needs_user","completed"}
            or not goals.valid_goal(goal,goals.mapping(goal).get("scope")) or not valid_consent(goal)
            or goal.get("goal_id")!=str(parent.pk) or goal.get("target")!="first_article_live"
            or any(type(goal["scope"].get(key)) is not type(value) or goal["scope"].get(key)!=value
                for key,value in current_scope.items() if key!="configuration_revision")):
            raise WebsiteAuthorityError("website_operation_cancelled","The original first-article goal is no longer active.")
    try:
        from .website_contract import positive_integer
        attempt = positive_integer(payload.get("operation_attempt", 1), name="operation_attempt")
        raw_epoch = payload.get("deletion_epoch", 0)
        if isinstance(raw_epoch, bool) or not str(raw_epoch).isdigit():
            raise ValueError("invalid deletion watermark")
        epoch = int(raw_epoch)
    except (ValueError, TypeError) as exc:
        raise WebsiteAuthorityError("website_operation_changed", "The operation attempt and deletion watermark must be integers.") from exc
    same_attempt = attempt == op.payload.get("attempt", 1)
    if not same_attempt and draft_resume_id and run_id == draft_resume_id:
        same_attempt = _retired_repair_attempt(run, op, attempt)
    if attempt < 1 or not same_attempt or epoch != deletion_epoch(connection):
        raise WebsiteAuthorityError("website_operation_changed", "The operation attempt or deletion watermark changed.")
    if op.state in {"cancelled", "deleted", "denied"} and not (cancellation or cancellation_receipt):
        raise WebsiteAuthorityError("website_operation_cancelled", "This operation was cancelled.")
    if op.state in {"completed", "failed", "blocked"} and not (worker_cleanup or restoration or cancellation or cancellation_receipt):
        incoming_status = payload.get("status")
        if str(incoming_status or "").strip().lower() == "needs_user":
            from workflow_runs.status import normalize_run_status
            incoming_status = normalize_run_status(incoming_status)
        event = payload.get("event_type") or payload.get("event")
        # Scan callbacks use "success" after the durable snapshot has already
        # completed the operation. A setup that finished without a pull request
        # (an adopted site registry or an already-ready setup) finalizes its run
        # before sending scaffold_complete the same way (La Vie, 22 Oct). This is
        # the same terminal outcome, not a request to reopen it; other events and
        # states keep their strict fence.
        if event in {"scan_complete", "scaffold_complete"} and incoming_status == "success":
            incoming_status = "completed"
        terminal_events = {
            "completed": {"article_complete", "generation_pr_opened", "publish_bundle_ready", "scan_complete", "article_system_setup_complete", "article_system_setup_completed", "scaffold_complete", "article_review_ready", "content_ready"},
            "failed": {"generation_failed", "error", "article_system_setup_failed", "article_system_setup_preview_failed"},
            "blocked": {"generation_blocked", "article_system_setup_failed", "article_system_setup_preview_failed"},
        }
        # A failure report from the same attempt restates the outcome the
        # operation already recorded; it does not reopen it. Content Factory
        # sends generation_failed with status "error" after its run update
        # closed the operation as failed or blocked (Talathrive and PawShare,
        # 27 Oct), so the refund decision and notification were lost.
        failure_report = event in {"generation_failed", "error", "article_system_setup_failed", "article_system_setup_preview_failed"}
        same_failure = (failure_report and op.state in {"failed", "blocked"}
            and str(incoming_status or "failed").strip().lower() in {"failed", "blocked", "error"})
        review_replay = False
        if op.state == "completed" and event == "article_system_setup_revision_ready":
            from .article_review_callbacks import processed_setup_review_replay
            review_replay = processed_setup_review_replay(payload, child_id=run_id)
        publish_continuation = _approved_publish_child_continuation(connection, op, run)
        if not review_replay and not publish_continuation and not same_failure and ((incoming_status and incoming_status != op.state) or (event and event not in terminal_events[op.state])):
            # B24: a stale-operation protocol fault; see system_stopped_runs.TERMINAL_RAISE_SITES.
            raise raise_site(WebsiteAuthorityError("website_operation_terminal", "This operation is terminal. Start a new reviewed attempt."),
                "website_operations.validate_operation")
    if cancellation_receipt:
        if (op.action != "workflow" or op.state not in {"pending", "running", "failed", "blocked", "cancelled"}
                or op.generation != connection.generation or str(payload.get("connection_generation")) != str(connection.generation)
                or payload.get("status") != "cancelled" or not run_id or run_id != op.payload.get("run_id")):
            raise WebsiteAuthorityError("cancellation_scope_mismatch", "A cancellation receipt must match the saved workflow attempt.")
    elif cancellation:
        if (op.action != "workflow" or op.state != "cancelled" or op.generation != connection.generation
                or str(payload.get("connection_generation")) != str(connection.generation) or not run_id or run_id != op.payload.get("run_id")):
            raise WebsiteAuthorityError("cancellation_scope_mismatch", "Cancellation is limited to the already-fenced operation.")
    elif worker_cleanup:
        allowed = op.payload.get("purge_run_ids", op.payload.get("stop_preview_run_ids", []))
        requested = payload.get("run_ids", [])
        if isinstance(requested, str):
            import json
            try:
                requested = json.loads(requested)
            except ValueError:
                requested = [requested]
        if (op.action != "purge" or op.generation != connection.generation
                or int(payload.get("connection_generation", 0)) != op.payload.get("previous_generation")
                or not isinstance(requested, list) or not set(requested).issubset(set(allowed))):
            raise WebsiteAuthorityError("worker_cleanup_scope_mismatch", "Cleanup is limited to the approved removal manifest.")
    elif restoration:
        if op.action == "remove-articles":
            from .website_removal import validate_worker_scope
            if (op.generation != connection.generation or payload.get("action") not in {"restoration", "restoration_read"}
                    or (payload["action"] == "restoration" and op.state != "applying")):
                raise WebsiteAuthorityError("restoration_scope_mismatch", "Review the current removal before applying it.")
            validate_worker_scope(op, payload)
            return op
        if (op.action != "cleanup" or op.generation != connection.generation
                or payload.get("setup_run_id") not in op.payload.get("setup_run_ids", [])):
            raise WebsiteAuthorityError("restoration_scope_mismatch", "Restoration is limited to the owned integration manifest.")
        if payload.get("action") == "restoration":
            approved = op.payload.get("approved_restoration") or {}
            if not isinstance(approved, dict) or not approved or payload.get("plan_digest") != approved.get("plan_digest") or payload.get("expected_base_sha") != approved.get("expected_base_sha"):
                raise WebsiteAuthorityError("restoration_approval_required", "Review and approve this exact inverse patch first.")
    elif op.generation != connection.generation:
        raise WebsiteAuthorityError("website_operation_changed", "The operation belongs to a previous connection generation.")
    return op


def _new_setup_source_preflight(connection, key, scan_id):
    """Check a new explicitly enrolled setup against GitHub outside the SQL locks."""
    from .website_connections import verify_repository_head
    from .website_contract import SetupSourceScanRequired
    from .website_hosted_build import current_setup_scan_source
    from .website_setup_preview import explicitly_enrolled

    if not explicitly_enrolled(getattr(getattr(connection, "organization", None), "domain", "")):
        return None, None
    if connection.operations.filter(idempotency_key=key).exists():
        # A saved execution owns its original request. If it disappears before the lock,
        # a replacement cannot inherit the skipped verification.
        return None, SetupSourceScanRequired()
    scan_sha = current_setup_scan_source(connection, scan_run_id=scan_id)
    if scan_sha:
        try:
            return verify_repository_head(connection, scan_sha), None
        except WebsiteAuthorityError as exc:
            if exc.authority_code != "website_source_changed":
                return None, exc
    return None, SetupSourceScanRequired()


def reserve_workflow_operation(connection, *, workflow, payload, pin_setup_source=False):
    """Reserve a stable operation before any dispatch, preserving debit identity."""
    from .website_connections import authority_guard
    if pin_setup_source:
        # The server chooses this pin after locking the operation. A client
        # value or a populated payload reused on retry cannot choose the SHA.
        payload.pop("expected_source_sha", None)
    # Request keys survive reload in the operation row. An in-flight logical
    # scan/setup also resumes when an older client minted a replacement key.
    # Billing appends its free-domain verdict after this operation is reserved.
    # Like the Roo authorization fields, it is separately validated billing
    # metadata and must not change the original execution identity at dispatch.
    digest = evidence_digest({key: value for key, value in payload.items() if not key.startswith("roo_points_") and key not in {
        "client_request_id", "idempotency_key", "roo_points_gate", "roo_points_authorized", "free_domain", "article_delivery_v1", "workflow_order_v1", "repair_facts_v1", "operation_id", "operation_attempt", "deletion_epoch", "dispatch_outbox_reserved"}})
    key = f"{connection.pk}:workflow:{payload['client_request_id']}"
    verified_sha, source_error = (None, None)
    if pin_setup_source:
        verified_sha, source_error = _new_setup_source_preflight(connection, key, payload.get("source_scan_run_id"))
    with authority_guard(payload, action="read"):
        active = None
        if workflow in {"repo_scan", "content_factory_scan", "article_system_setup"}:
            from workflow_runs.models import ContentFactoryRun
            candidates = connection.operations.select_for_update().filter(
                generation=connection.generation, action="workflow", state__in=["running", "pending"],
                payload__request_digest=digest,
            )
            for candidate in candidates:
                run = ContentFactoryRun.objects.select_for_update().filter(
                    run_id=candidate.payload.get("run_id"), organization_id=connection.organization_id,
                ).first() if candidate.payload.get("run_id") else None
                if run and run.status in TERMINAL_WORKFLOW_STATES:
                    saved = run.run_request or {}
                    if (saved.get("operation_id") != str(candidate.pk)
                            or saved.get("website_connection_id") != str(connection.pk)
                            or saved.get("connection_generation") != connection.generation
                            or saved.get("operation_attempt", 1) != candidate.payload.get("attempt", 1)):
                        raise WebsiteAuthorityError("website_operation_changed", "Refresh the saved setup before starting another attempt.")
                    candidate.state = workflow_operation_state(run)
                    candidate.receipt = {**(candidate.receipt or {}), "status": candidate.state,
                        "run_id": run.run_id, "remote_outcome_unknown": False}
                    candidate.save(update_fields=["state", "receipt", "updated_at"])
                    continue
                active = candidate
                break
        if active:
            key = active.idempotency_key
            payload["client_request_id"] = active.payload["client_request_id"]
        op, created = WebsiteConnectionOperation.objects.get_or_create(idempotency_key=key,
            defaults={"connection": connection, "generation": connection.generation, "action": "workflow", "state": "running",
                "payload": {"workflow": workflow, "attempt": 1, "deletion_epoch": deletion_epoch(connection), "request_digest": digest,
                    "installation_id": connection.installation_id, "repository_id": connection.repository_id,
                    "original_connection_generation": connection.generation,
                    **({"first_article_goal_operation_id":payload["first_article_goal_operation_id"]} if payload.get("first_article_goal_operation_id") else {}),
                    "client_request_id": payload["client_request_id"]}})
        if (op.generation != connection.generation or op.payload.get("workflow") != workflow
                or op.payload.get("request_digest") != digest or op.state in {"cancelled", "deleted", "denied"}):
            raise WebsiteAuthorityError("operation_key_conflict", "This request identity belongs to different or cancelled work.")
        from .setup_delivery_enrollment import enroll_setup_delivery
        fields = ["receipt", "updated_at"]
        source_sha = None
        if pin_setup_source:
            # A retry keeps the original pin, including its absence on old
            # operations. A new key takes fresh evidence for this generation.
            source_sha = op.payload.get("expected_source_sha")
            if created:
                from .website_hosted_build import current_scan_source, current_setup_scan_source
                from .website_contract import SetupSourceScanRequired

                if source_error is not None:
                    raise source_error
                root_setup = getattr(connection, "app_root", None) == ""
                resolve_scan = current_setup_scan_source if verified_sha or root_setup else current_scan_source
                source_sha = resolve_scan(connection, scan_run_id=payload.get("source_scan_run_id"))
                if (verified_sha and source_sha != verified_sha) or (root_setup and not source_sha):
                    # Raising inside the website transaction rolls back this empty reservation.
                    # Existing operations retain their original pre-rollout pin on replay.
                    raise SetupSourceScanRequired()
            if source_sha:
                payload["expected_source_sha"] = source_sha
                if created:
                    op.payload = {**op.payload, "expected_source_sha": source_sha,
                                  "source_scan_run_id": payload.get("source_scan_run_id") or ""}
                    from .website_nested_review import scope_for

                    nested_review = scope_for(connection)
                    if nested_review:
                        op.payload["nested_model_led_review"] = nested_review
        payload.update(operation_id=str(op.pk), operation_attempt=op.payload.get("attempt", 1), deletion_epoch=deletion_epoch(connection))
        if enroll_setup_delivery(op, payload, connection, workflow, new_run=created) or (created and source_sha):
            fields.insert(0, "payload")
        op.receipt = {**(getattr(op, "receipt", None) or {}), "dispatch_outcome": "new_attempt" if created else "replayed"}
        op.save(update_fields=fields)
        from .website_connections import extend_owner_operation_contract
        extend_owner_operation_contract({key: payload[key] for key in OPERATION_FIELDS})
    return op


def bind_operation_run(operation, run):
    """Bind a returned run only if cancellation has not superseded dispatch."""
    from .website_connections import authority_guard, contract_for
    binding = {**contract_for(operation.connection), "operation_id": str(operation.pk), "operation_attempt": operation.payload.get("attempt", 1),
        "deletion_epoch": operation.payload.get("deletion_epoch", 0)}
    try:
        with authority_guard(binding, action="read"):
            operation.refresh_from_db()
            operation.payload = {**operation.payload, "run_id": run.run_id}
            state = workflow_operation_state(run)
            if operation.state in TERMINAL_WORKFLOW_STATES and state == "running":
                state = operation.state
            operation.state = state
            operation.receipt = {"status": operation.state, "run_id": run.run_id, "repository_modified": None, "remote_outcome_unknown": True}
            operation.save(update_fields=["payload", "state", "receipt", "updated_at"])
    except WebsiteAuthorityError:
        # An ambiguous response can arrive after cancellation. Retain only the
        # remote reference for cleanup; never resurrect the operation or run.
        from organizations.models import Organization
        from .website_models import WebsiteConnection
        from workflow_runs.models import ContentFactoryRun
        with transaction.atomic():
            Organization.objects.select_for_update().get(pk=operation.connection.organization_id)
            website = WebsiteConnection.objects.select_for_update().get(pk=operation.connection_id)
            op = WebsiteConnectionOperation.objects.select_for_update().get(pk=operation.pk)
            op.payload = {**op.payload, "run_id": run.run_id}
            op.state = "cancelled"
            op.save(update_fields=["payload", "state", "updated_at"])
            current = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
            from .website_cancellation_retirement import bindings_for
            cleanup, _ = WebsiteConnectionOperation.objects.get_or_create(idempotency_key=f"{website.pk}:late-dispatch:{op.pk}", defaults={
                "connection": website, "generation": website.generation, "action": "cancel-operation" if op.generation == website.generation else "disconnect",
                "payload": {"previous_generation": op.generation, "cancelled_operation_id": str(op.pk), "cancel_run_ids": [run.run_id], "stop_preview_run_ids": [run.run_id],
                    "cancel_run_bindings": bindings_for([current])},
                "receipt": {"status": "late_dispatch_cancel_requested", "remote_cleanup_pending": True, "repository_modified": None}})
            # A completed callback may have won before we acquired consent
            # locks. Read its current history under lock before cancelling.
            from .run_reconciliation import authoritative_run
            if authoritative_run(current) or current.status in {"completed", "denied", "cancelled"}:
                run.status, run.resume_available, run.error, run.result = current.status, current.resume_available, current.error, current.result
            else:
                current.status, current.resume_available, current.error = "cancelled", False, "Website authority changed during dispatch."
                current.save(update_fields=["status", "resume_available", "error", "updated_at"])
                run.status, run.resume_available, run.error = current.status, current.resume_available, current.error


CHANNEL_CHOICE_ACTION = "choose_article_channel"


def without_stale_channel_options(receipt):
    """A copy of ``receipt`` that offers ``channel_options`` only when its current stop asks for a channel.

    Receipts saved before the write-side fix can still carry an earlier stop's
    ``["portable"]`` beside a repairable, owner-retryable stop; clients read
    that as "This site can't be done yet".
    """
    receipt = dict(receipt or {})
    action = receipt.get("user_action") if isinstance(receipt.get("user_action"), dict) else {}
    failure = receipt.get("failure") if isinstance(receipt.get("failure"), dict) else {}
    klass = failure.get("failure_class") or receipt.get("failure_class")
    offered = (action.get("id") == CHANNEL_CHOICE_ACTION or klass == "unsupported"
               or receipt.get("status") == "cant_be_done_yet")
    if "channel_options" in receipt and not offered:
        receipt.pop("channel_options")
    return receipt


def prepare_receipt(op, *, preview_recovery=None):
    """Describe saved preparation without promising an unscheduled retry.

    The returned copy also corrects historical terminal receipts on read;
    it never mutates the persisted receipt or writes the operation.
    """
    from .website_prepare_counters import at_cap, owner_can_retry, same_failure_stops
    receipt = without_stale_channel_options(op.receipt)
    if op.state in {"pending", "running"}:
        from .website_setup_restart import restarting
        if restarting(op):
            receipt["restarted_setup"] = True
    from .website_prepare_setup_cap import held_for_staff
    if op.state == "cancelled" and held_for_staff(op.state, receipt):
        receipt["message"] = "Website preparation is stopped. Select Try again to ask the MLAI team to review the setup attempt limit."
    recovery = receipt.pop("staff_setup_recovery_v1", None)
    from .staff_verified_setup_recovery import CLAIM as VERIFIED_RECOVERY, holds as holds_verified_recovery
    receipt.pop(VERIFIED_RECOVERY, None)
    if holds_verified_recovery(op):
        receipt.update(owner_can_retry=False, retryable=False)
        return receipt
    if (isinstance(recovery, dict) and recovery.get("run_id") == receipt.get("child_run_id")
            and receipt.get("status") in {"recovering_setup", "working", "needs_you", "needs_attention", "setup_merged"}):
        receipt.update(owner_can_retry=False, retryable=False)
        for key in ("failure", "failure_class", "blocked_step", "error_code", "last_error"):
            receipt.pop(key, None)
        return receipt
    if preview_recovery:
        from .website_preview_recovery import COPY
        receipt["message"] = COPY[preview_recovery["state"]][1]
        receipt.update(owner_can_retry=False, retryable=False)
        if preview_recovery["state"] != "review_required":
            # Older clients also follow the legacy action and link. A stale
            # review must disappear from both places, without rewriting history.
            receipt.pop("user_action", None)
            if isinstance(receipt.get("content_files"), dict):
                receipt["content_files"] = {k: v for k, v in receipt["content_files"].items()
                                            if k not in ("pr_url", "pr_number")}
        return receipt
    if receipt.get("status") == "staff_fixing":
        from .article_roo_alerts import SENT, acknowledged
        if acknowledged(op=op):
            receipt["message"] = SENT
    if receipt.get("status") in {"staff_fixing", "cant_be_done_yet", "delivered_not_live", "handoff_prepared"}:
        # B11/B25: ours to fix, or an honest closed-list answer; never "Try again".
        # C7: delivered as content files, not yet live; a retry cannot change that.
        # Project the B4 owner flag too: the stored failure envelope can still
        # say retryable, and clients read owner_can_retry to hide Try again.
        receipt["owner_can_retry"] = False
        return receipt
    message = str(receipt.get("message") or "")
    scheduled = op.state == "pending" and getattr(op, "next_attempt_at", None) is not None
    if scheduled:
        return receipt
    from .website_setup_doctor_repairs import founder_view, queued_for
    if queued_for(op, receipt):
        # Setup doctor: a stop of ours that the next sweep re-opens is never the founder's to press.
        return founder_view(receipt)
    # Beside ``retryable`` (the system retries by itself), never instead of it.
    receipt["owner_can_retry"] = owner_can_retry(op.state, receipt)
    retry_promise = r"will\s+(?:automatically\s+)?(?:retry|be retried)|retry\s+automatically|automatically\s+retry"
    promise = re.search(retry_promise, message, flags=re.IGNORECASE)
    stopped = op.state in {"needs_attention", "stopped"}
    failure = receipt.get("failure")
    if stopped and ("goal" in receipt or "article_preview" in (getattr(op, "payload", None) or {})):
        # Only restart_setup can preserve the source selection, consent and
        # existing goal ledger together. The owner journey offers it separately.
        receipt["owner_can_retry"] = False
    if stopped and str(receipt.get("reason_code") or "").upper() in {"SEED_DETAIL_ROUTE_NOT_RENDERED", "ADOPTED_SEED_DETAIL_ROUTE_NOT_RENDERED"}:
        # A settled browser failure cannot be waiting for a deployment. Keep
        # the original evidence, budget and retry decision, even on old stops.
        receipt.update(status="needs_attention", retryable=False,
                       message="The articles page opened, but the example article did not pass the website check.")
        return receipt
    if stopped and receipt.get("failure_taxonomy_policy_applied") and isinstance(failure, dict) and failure.get("schema_version") == 1 and failure.get("failure_class") == "unsupported":
        # Internal B1 contract/authority failures have no invented owner retry.
        receipt["status"] = "needs_attention"
        receipt["message"] = failure["user_message"]
        return receipt
    if not stopped and not promise:
        return receipt
    reason = re.sub(rf"(?:\b(?:it|we|this operation)\s+)?(?:{retry_promise})[^.!?]*(?:[.!?]|$)",
        "", message, flags=re.IGNORECASE)
    reason = reason.strip() or "Website preparation could not finish."
    if stopped and not reason.startswith("We stopped"):
        failures = receipt.get("step_failures")
        failures = failures if isinstance(failures, dict) else {}
        # Step failures reset on every new attempt; the stop streak does not
        # (plan B4), so the third identical stop says 3.
        counts = [*failures.values(), receipt.get("deployment_attempts"), same_failure_stops(receipt)]
        attempts = max([value for value in counts if type(value) is int and value > 0] + [1])
        follow = ("We've told the MLAI team, who will pick it up from here." if at_cap(receipt)
                  else "Use Try again when you're ready." if receipt["owner_can_retry"] else "")
        reason = f"We stopped after {attempts} {'attempt' if attempts == 1 else 'attempts'}: {reason.rstrip('.')}. {follow}".rstrip()
    if stopped:
        receipt["status"] = "needs_attention" if op.state == "needs_attention" else "stopped"
    receipt["message"] = reason
    return receipt


def operation_summary(op):
    """Public receipt without internal provider credentials or source bodies."""
    state = op.state
    if op.action == "workflow" and state in {"running", "pending"} and op.payload.get("run_id"):
        from workflow_runs.models import ContentFactoryRun
        run = ContentFactoryRun.objects.filter(run_id=op.payload["run_id"]).first()
        if run and run.status in {"completed", "failed", "cancelled", "denied", "blocked"}:
            state = workflow_operation_state(run)
    from .website_preview_recovery import project
    recovery = project(op)
    receipt = prepare_receipt(op, preview_recovery=recovery) if op.action == "prepare" else op.receipt
    if op.action == "reset" and op.payload.get("recheck"):
        receipt = {**receipt, "recheck": True}
        if state == "rechecking":
            state = "running"
    if op.action == "workflow" and "setup_authorization_incident_v1" in (receipt or {}):
        receipt = dict(receipt)
        receipt.pop("setup_authorization_incident_v1")
    if op.action == "prepare":
        from .website_goal_audit import public_receipt
        from .website_verifier_recovery import RECEIPT
        receipt.pop(RECEIPT, None)
        receipt = public_receipt(op, receipt)
        # Callbacks wake the operation before preparation rewrites its saved
        # review request. Like website_status, only offer that action while
        # waiting for the owner. Leave the durable receipt intact.
        action = receipt.get("user_action")
        if (state in {"pending", "running"} and isinstance(action, dict)
                and action.get("id") in ("review_setup", "approve_setup")):
            receipt.pop("user_action")
            if receipt.get("status") == "needs_you":
                receipt.update(status="working", message="Checking the website setup.")
            if receipt.get("failure_class") == "needs_user":
                receipt.pop("failure_class")
    if op.action == "workflow" and "verification_failure" in (receipt or {}):
        receipt = {key: value for key, value in receipt.items() if key != "verification_failure"}
    next_attempt = getattr(op, "next_attempt_at", None)
    if op.action == "prepare" and state not in {"pending", "running"}:
        next_attempt = None
    return {"id": str(op.pk), "action": op.action, "state": state, "attempt": op.payload.get("attempt", 1),
        **({"previewRecovery": recovery} if recovery else {}),
        "runId": op.payload.get("run_id"), "updatedAt": op.updated_at.isoformat(), "receipt": receipt,
        "nextAttemptAt": next_attempt.isoformat() if next_attempt else None}


def cancel_operation(config, *, data, idempotency_key):
    """Fence exactly one operation before remote cancellation is reconciled."""
    from .website_connections import authority_guard, contract_for
    from workflow_runs.models import ContentFactoryRun
    try:
        identifier = UUID(str(data.get("operation_id")))
    except (TypeError, ValueError, AttributeError) as exc:
        raise WebsiteAuthorityError("invalid_operation_id", "Select a valid website operation.", status=422) from exc
    binding = {**connection_contract(data), "domain": config.organization.domain, "github_repo": config.github_repo}
    with authority_guard(binding, action="read") as connection:
        op = connection.operations.select_for_update().filter(pk=identifier, generation=connection.generation, action__in=["workflow", "prepare"]).first()
        if op is None:
            raise WebsiteAuthorityError("website_operation_not_found", "Select a current website operation.", status=404)
        from .website_contract import positive_integer
        attempt = positive_integer(data.get("operation_attempt", 1), name="operation_attempt")
        if attempt != op.payload.get("attempt", 1) or str(data.get("deletion_epoch", 0)) != str(deletion_epoch(connection)):
            raise WebsiteAuthorityError("website_operation_changed", "Refresh this operation before cancelling it.")
        if op.state in {"completed", "failed", "denied", "deleted"} or (op.action == "prepare" and op.state not in {"pending", "running", "needs_user", "needs_attention", "cancelled"}):
            raise raise_site(WebsiteAuthorityError("website_operation_terminal", "This operation has finished. Review its recorded effects or prepare a removal proposal."),
                "website_operations.cancel_operation_finished")
        run = ContentFactoryRun.objects.filter(run_id=op.payload.get("run_id"), organization=connection.organization).first()
        if op.action != "prepare" and run and workflow_operation_state(run) in {"completed", "failed", "denied", "blocked"}:
            raise raise_site(WebsiteAuthorityError("website_operation_terminal", "The worker has finished this operation. Review its recorded effects."),
                "website_operations.cancel_operation_worker_finished")
        effects = list(connection.repository_mutations.filter(run_id=op.payload.get("run_id", "")).values("pr_url", "branch", "head_sha", "status"))
        op.state = "cancelled"
        op.next_attempt_at = None
        op.receipt = {**op.receipt, "status": "cancelled_by_user" if op.action == "prepare" else "cancelled", "repository_modified": bool(effects) or None, "remote_effects": effects,
            "remote_outcome_unknown": not bool(effects), "cancellation_undoes_remote_writes": False, "remote_cleanup_pending": True}
        if op.action == "prepare":
            # The stopped receipt (and its cleanup follow-up's copy) must not keep
            # reporting the step that was in progress.
            op.receipt["message"] = "Website preparation stopped."
        op.save(update_fields=["state", "receipt", "next_attempt_at", "updated_at"])
        if op.action == "prepare":
            from .website_first_article_refunds import reserve_refund
            reserve_refund(op)
        from django.db.models import Q
        candidates = ContentFactoryRun.objects.filter(organization=connection.organization).filter(
            Q(run_request__operation_id=str(op.pk)) | Q(run_request__first_article_goal_operation_id=str(op.pk))
            | Q(result__run_owner_execution_v1__current_scope__operation_id=str(op.pk)))
        from .run_reconciliation import authoritative_run
        from .run_execution_control import current_execution_request
        run_ids = []
        for candidate in candidates:
            if authoritative_run(candidate):
                try:
                    current = current_execution_request(candidate)
                except (ValueError, TypeError, KeyError):
                    current = None
                if current is not None and str(op.pk) not in {current.get("operation_id"), current.get("first_article_goal_operation_id")}:
                    continue
            run_ids.append(candidate.run_id)
        child_operations = []
        if op.action == "prepare":
            child_id = op.receipt.get("child_run_id") or op.payload.get("run_id")
            if child_id and child_id not in run_ids:
                run_ids.append(child_id)
            # Stopping preparation keeps an open setup pull request publishable.
            from .website_connections import setup_pr_open
            kept = {row.run_id for row in ContentFactoryRun.objects.filter(run_id__in=run_ids,
                organization=connection.organization, workflow="article_system_setup", status="completed") if setup_pr_open(row)}
            run_ids = [item for item in run_ids if item not in kept]
            child_operations = list(connection.operations.filter(generation=connection.generation, action="workflow",
                payload__run_id__in=run_ids).values_list("id", flat=True)) if run_ids else []
            connection.operations.filter(pk__in=child_operations).exclude(state__in=["completed", "failed", "denied", "deleted"]).update(
                state="cancelled", next_attempt_at=None, updated_at=timezone.now())
        from .website_cancellation_retirement import bindings_for
        cancel_runs = list(ContentFactoryRun.objects.select_for_update().filter(
            run_id__in=run_ids, organization=connection.organization).order_by("pk"))
        cancel_bindings = bindings_for(cancel_runs)
        ContentFactoryRun.objects.filter(pk__in=[run.pk for run in cancel_runs if not authoritative_run(run)]).update(
            status="cancelled", resume_available=False, error="Website operation cancelled.", updated_at=timezone.now())
        followup, _ = WebsiteConnectionOperation.objects.get_or_create(idempotency_key=f"{connection.pk}:cancel:{idempotency_key}", defaults={
            "connection": connection, "generation": connection.generation, "action": "cancel-operation", "payload": {"cancel_run_ids": run_ids,
                "stop_preview_run_ids": run_ids, "cancelled_operation_id": str(op.pk), "cancelled_action": op.action,
                "cancel_run_bindings": cancel_bindings,
                "cancelled_child_operation_ids": [str(item) for item in child_operations], "previous_generation": connection.generation},
            "receipt": dict(op.receipt)})
        return followup


def observe_workflow_status(run, payload=None):
    """Acknowledge an accepted worker observation for the current attempt only."""
    from .website_run_authority import event_owned, execution_request
    request = execution_request(run)
    identifier = request.get("operation_id")
    if not identifier:
        return
    op = WebsiteConnectionOperation.objects.select_for_update().filter(pk=identifier, action="workflow").first()
    if (op is None or op.generation != request.get("connection_generation")
            or str(op.connection_id) != request.get("website_connection_id")
            or op.payload.get("run_id") != run.run_id
            or op.payload.get("attempt", 1) != request.get("operation_attempt", 1)
            or op.state in {"cancelled", "deleted", "denied"}):
        return
    state = str(run.status)
    if not event_owned(run) and op.payload.get("resume_pending") and state in {"failed", "blocked"}:
        from .run_state import execution_version
        incoming = payload if isinstance(payload, dict) else {}
        incoming_request = incoming.get("run_request") if isinstance(incoming.get("run_request"), dict) else {}
        attempt = incoming.get("operation_attempt", incoming_request.get("operation_attempt"))
        # The worker mirrors its manual claim while the article is still
        # blocked. Closing the attempt here would refuse the queued snapshot.
        # A rollback removes the claim, so a real stop still settles normally.
        result = run.result if isinstance(run.result, dict) else {}
        claim = result.get("precondition_resume_claim")
        if (state == "blocked" and attempt == op.payload.get("attempt")
                and getattr(run, "workflow", "") in {"article_generation", "direct_generate", "confirmed_topic"}
                and result.get("precondition_status") == "precondition_failed"
                and isinstance(claim, dict) and str(claim.get("owner") or "").startswith("manual:")
                and claim.get("claimed_at") and not claim.get("scan_run_id")):
            return
        version = execution_version(run.result or {})
        baseline = op.payload.get("resume_execution_version")
        if attempt != op.payload.get("attempt") and (not version or not baseline or tuple(version) <= tuple(baseline)):
            return
    state = workflow_operation_state(run)
    if op.state == "completed" and state != op.state:
        return
    if not event_owned(run) and op.state in {"failed", "blocked"} and state != op.state and state not in {"cancelled", "denied"}:
        return
    op.state = state
    op.payload = {**op.payload, "resume_pending": False}
    op.receipt = {**(op.receipt or {}), "status": state, "run_id": run.run_id, "remote_outcome_unknown": False}
    op.save(update_fields=["state", "payload", "receipt", "updated_at"])
    if op.payload.get("first_article_goal_operation_id"):
        from .website_prepare import wake_prepare_after_commit
        wake_prepare_after_commit(op.connection_id)


def advance_workflow_attempt(run, *, preserve_run_clock=False, follow_moved_preview=False,
                             expected_stopped_attempt=None, sweep_redrive_version=None):
    """Fence a resumed attempt; policy commands keep the original activity clock.

    ``follow_moved_preview`` is only for the owner's preview retry, which
    Content Factory re-pins to a moved site commit (see authority_guard).
    """
    from workflow_runs.models import ContentFactoryRun
    from .website_connections import authority_guard, scoped_run_contract, contract_for, extend_owner_operation_contract
    binding = scoped_run_contract(run)
    from .run_ownership import owner_receipt
    owned = (owner_receipt(run) or {}).get("authority", {}).get("event_protocol") == 1
    original_run = run
    follow = {"follow_moved_preview": True} if follow_moved_preview else {}
    if expected_stopped_attempt is not None:
        follow["require_current_head"] = True
    # A staff continuation needs the original setup source even when ordinary reads can follow a moved head.
    authority = "setup" if expected_stopped_attempt is not None else "read"
    from .run_user_resume import failed_target_repair, original_draft_ready
    if authority == "read" and sweep_redrive_version is None and failed_target_repair(run):
        follow["draft_resume_id"] = run.run_id
    with authority_guard(binding, action=authority, **follow) as website:
        identifier = binding.get("operation_id")
        op = None
        if sweep_redrive_version is not None:
            from .failure_policy_engine import owns_recovery
            from .run_reconciliation import authoritative_run

            if identifier:
                op = WebsiteConnectionOperation.objects.select_for_update().get(pk=identifier, connection=website)
            run = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
            if (run.status != "blocked" or run.updated_at != original_run.updated_at
                    or run.run_request != original_run.run_request or run.organization_id != website.organization_id
                    or authoritative_run(run)
                    or (op is not None and (op.action != "workflow" or op.payload.get("run_id") != run.run_id))
                    or (run.result or {}).get("sweep_redrive_attempted") or owns_recovery(run)):
                raise WebsiteAuthorityError("website_operation_changed", "The blocked run changed before automatic resume.")
        if owned:
            from .run_ownership import current_execution_ticket, RunOwnershipConflict
            expected_ticket = current_execution_ticket(run)
            run = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
            if current_execution_ticket(run) != expected_ticket:
                raise RunOwnershipConflict("The authorized execution changed before resume.")
        if not identifier:
            # Older saved runs have consent identity but predate the operation
            # ledger. Upgrade only an eligible run under the current consent
            # lock, with a stable identity; never revive removed/finished work.
            if run.status not in {"failed", "blocked", "running", "queued"} or deletion_epoch(website):
                raise WebsiteAuthorityError("website_operation_required", "A current operation identity is required to resume this run.")
            legacy, _ = WebsiteConnectionOperation.objects.get_or_create(
                connection=website, generation=website.generation,
                idempotency_key=f"{website.pk}:legacy-resume:{run.pk}",
                defaults={"action": "workflow", "state": "failed",
                    "payload": {"workflow": run.workflow, "run_id": run.run_id, "attempt": 1, "deletion_epoch": 0}},
            )
            identifier = legacy.pk
        if op is None:
            op = WebsiteConnectionOperation.objects.select_for_update().get(pk=identifier, connection=website)
        if (getattr(run, "workflow", "") == "repo_scan" and binding.get("scan_purpose") == "setup_repair"
                and op.payload.get("run_id") != run.run_id):
            raise WebsiteAuthorityError("website_operation_changed",
                "Resume the original article after checking the website connection.")
        if failed_target_repair(run):
            # Recheck under the existing website and operation fences. A
            # restart, cancellation or refund may have won since the page load.
            current = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
            if current.run_request != run.run_request or not original_draft_ready(current):
                raise WebsiteAuthorityError("website_operation_changed",
                    "Check the saved draft and website setup before resuming this article.")
        if expected_stopped_attempt is not None and (op.state != "blocked"
                or op.payload.get("attempt") != expected_stopped_attempt or binding.get("operation_attempt") != expected_stopped_attempt):
            raise WebsiteAuthorityError("website_operation_changed", "The stopped website attempt changed.")
        if op.state == "completed":
            if _approved_publish_child_continuation(website, op, run):
                fields = {key: run.run_request[key] for key in OPERATION_FIELDS}
                extend_owner_operation_contract(fields)
                return fields
            raise raise_site(WebsiteAuthorityError("website_operation_terminal", "Completed website work cannot be resumed."),
                "website_operations.resume_completed")
        if op.state not in {"failed", "blocked", "running", "pending"}:
            raise WebsiteAuthorityError("website_operation_cancelled", "This operation cannot be resumed.")
        previous_attempt = int(op.payload.get("attempt", 1))
        # Retransmission of an ambiguous resume uses the same reserved attempt.
        request_attempt = int(binding.get("operation_attempt", 1))
        if not (op.payload.get("resume_pending") and op.state in {"pending", "running"} and request_attempt == previous_attempt):
            from .run_state import execution_version
            op.payload = {**op.payload, "attempt": previous_attempt + 1, "resume_pending": True,
                "resume_execution_version": execution_version(run.result or {})}
        op.state = "running"
        op.save(update_fields=["payload", "state", "updated_at"])
        fields = {"operation_id": str(op.pk), "operation_attempt": op.payload["attempt"], "deletion_epoch": deletion_epoch(website)}
        if owned:
            from .run_execution_control import append_execution_ticket, require_current_principal
            from .run_ownership import current_execution_ticket, WIRE_REQUEST_KEY, WIRE_EXECUTION_KEY, wire_identity
            require_current_principal(run)
            scope = {**current_execution_ticket(run)["scope"], **fields}
            key = evidence_digest({"reason": "operation_resume", "run_pk": run.pk,
                                   "operation_id": str(op.pk), "attempt": fields["operation_attempt"]})
            ticket = append_execution_ticket(run, control_key=key, reason="operation_resume", scope=scope)
            original_run.result = run.result
            extend_owner_operation_contract(fields)
            return {**fields, WIRE_REQUEST_KEY: wire_identity(owner_receipt(run)), WIRE_EXECUTION_KEY: ticket}
        # The consent guard verified the saved scope. Advancing an execution
        # must not add absent target/root fields or change its original payment.
        run.run_request = {**(run.run_request or {}), **fields}
        from .setup_delivery_enrollment import enroll_setup_delivery
        if enroll_setup_delivery(op, run.run_request, website, getattr(run, "workflow", "")):
            op.save(update_fields=["payload", "updated_at"])
        if sweep_redrive_version is not None:
            run.result = {**(run.result or {}), "sweep_redrive_attempted": True,
                          "sweep_redrive_version": sweep_redrive_version}
            original_run.result = run.result
            original_run.run_request = run.run_request
            run.save(update_fields=["run_request", "result"] if preserve_run_clock else ["run_request", "result", "updated_at"])
        else:
            run.save(update_fields=["run_request"] if preserve_run_clock else ["run_request", "updated_at"])
        extend_owner_operation_contract(fields)
        return fields
