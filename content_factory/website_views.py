"""Owner-scoped website management and internal worker authorization APIs."""

from functools import wraps
import importlib
import re
import uuid

from django.db import OperationalError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import HasRooApiKey
from .website_contract import WebsiteAuthorityError, connection_contract, sanitized_evidence
from .website_connections import (
    authority_guard, bind_website, contract_for, scoped_run_contract,
    summary_for, transition_connection, owner_operation_scope,
    run_action_authority,
)


def _context(request, *, portable=False, run_id=None):
    """Resolve the selected company; ``portable`` owner operations may run without a website.

    With ``portable`` (or a ``run_id``), a new-journey startup with no website
    resolves for an explicit portable request or one of its portable runs
    (P1.6, IF-P1-08). Every other request resolves exactly as before.
    """
    from .vibe_marketing_views import _resolve_context_or_response, _explicit_company_scope_required_response, _get_config
    if portable or run_id:
        from .no_website_capabilities import resolve_portable_context_or_response
        context, error = resolve_portable_context_or_response(request, run_id=run_id)
    else:
        context, error = _resolve_context_or_response(request)
    if error:
        return None, None, error
    error = _explicit_company_scope_required_response(request, context)
    return context, _get_config(context.organization), error


def guarded_owner_operation(action, *, bind_selected=False, run_operation=False, local_only=False,
                            nested_review_dispatch=False):
    """Check browser-provided generation before entering legacy mutation paths."""
    def decorate(method):
        @wraps(method)
        def wrapped(self, request, *args, **kwargs):
            from .vibe_marketing_views import _run_belongs_to_context
            from workflow_runs.models import ContentFactoryRun
            context, config, error = _context(
                request, portable=not run_operation and action == "read",
                run_id=(kwargs.get("run_id") or (args[0] if args else None)) if run_operation else None)
            if error:
                return error
            def invoke():
                from .website_goal_audit import observe_owner_http
                observe_owner_http(request, context, config, action=kwargs.get("action") or action,
                    run_id=(kwargs.get("run_id") or (args[0] if args else None)) if run_operation else None)
                return method(self, request, *args, **kwargs)
            try:
                from .portable_drafts import explicit_portable_request, original_portable_run
                if not run_operation and action == "read" and explicit_portable_request(request.data):
                    expected = connection_contract(request.data)
                    if expected:
                        current = config.website_connection
                        if current is None or any(connection_contract(contract_for(current)).get(key) != value for key, value in expected.items() if key != "connection_target_id"):
                            raise WebsiteAuthorityError("website_connection_changed", "The reviewed website connection changed. Refresh before continuing.")
                        with authority_guard({**dict(request.data), "domain": context.organization.domain, "github_repo": current.github_repo}, action="portable"):
                            pass
                    return invoke()
                run_action = kwargs.get("action")
                if run_operation and run_action in {"cancel", "deny", "refresh-setup-pr-status"}:
                    return invoke()
                if run_operation:
                    run_id = kwargs.get("run_id") or (args[0] if args else None)
                    run = ContentFactoryRun.objects.filter(run_id=run_id).first()
                    if run is None or not _run_belongs_to_context(run, context):
                        return Response({"detail": "Run not found."}, status=404)
                    from .run_reconciliation import authoritative_run
                    if original_portable_run(run) and run_action == "approve" and authoritative_run(run):
                        # Owned approval records exact parent review consent;
                        # publication still requires a separately admitted child.
                        return invoke()
                    if original_portable_run(run) and run_action not in {"approve", "publish-pr", "promote-bundle", "merge-publish-pr", "retry-preview-quality"}:
                        if connection_contract(request.data):
                            raise WebsiteAuthorityError("website_connection_changed", "A portable draft cannot acquire repository authority.")
                        if any(request.data.get(key) not in (None, "", "content_only") for key in (
                            "delivery_mode", "deliveryMode", "resolved_delivery_mode", "resolvedDeliveryMode",
                        )):
                            raise WebsiteAuthorityError("portable_repository_access_denied", "A confirmed portable draft cannot switch to repository delivery. Start a separately reviewed repository run.")
                        return invoke()
                    payload = scoped_run_contract(run)
                    expected = connection_contract(request.data)
                    if expected and any(connection_contract(payload).get(key) != value for key, value in expected.items()):
                        raise WebsiteAuthorityError("website_connection_changed", "This run belongs to a previous website connection.")
                    from .run_ownership import owner_receipt, admission_enabled
                    if run_action in {"promote-bundle", "publish-pr"} and (owner_receipt(run) is not None or admission_enabled()):
                        # This is a new child execution. The canonical controller
                        # checks actual publisher, retained review source and fresh
                        # destination before any placeholder or provider request.
                        with owner_operation_scope(payload):
                            return invoke()
                else:
                    requested_repo = str(request.data.get("github_repo") or request.data.get("githubRepo") or config.github_repo or "").strip()
                    from .vibe_marketing_views import _github_repo_company_conflict_response
                    conflict = _github_repo_company_conflict_response(context=context, requested_repo=requested_repo)
                    if conflict:
                        return conflict
                    expected = connection_contract(request.data)
                    current = config.website_connection
                    newly_bound = False
                    requested_root = request.data.get("appRoot", request.data.get("app_root", current.app_root if current else ""))
                    requested_branch = request.data.get("branch", current.branch if current else "")
                    root_changed = current is not None and str(requested_root or "").strip("/") not in {current.app_root, "." if not current.app_root else current.app_root}
                    branch_changed = current is not None and "branch" in request.data and requested_branch != current.branch
                    if bind_selected and (current is None or current.github_repo.casefold() != requested_repo.casefold() or root_changed or branch_changed):
                        current = bind_website(config, user=request.user, repo=requested_repo,
                            app_root=requested_root, branch=requested_branch, expected=request.data)
                        newly_bound = True
                    if current is None:
                        from .website_connection_codes import not_connected
                        raise not_connected("Connect this website before continuing.")
                    if not expected and not newly_bound:
                        raise WebsiteAuthorityError("website_connection_required", "Reload the web app or update MLAI, then reconnect this website.")
                    payload = contract_for(current) if newly_bound else expected
                    payload.update(domain=context.organization.domain, github_repo=requested_repo)
                effective_action = action
                if run_operation and run_action:
                    effective_action = run_action_authority(run, run_action)
                # The owner's preview retry may follow a moved site commit;
                # Content Factory re-pins the run before it builds.
                follow = {"follow_moved_preview": True} if run_operation and effective_action == "preview" else {}
                if run_operation and run_action == "resume":
                    from .run_user_resume import failed_target_repair
                    if failed_target_repair(run):
                        # Only preflight may read through a stopped repair's newer
                        # attempt. Dispatch rechecks ordinary authority after the
                        # original draft has reserved its own current attempt.
                        effective_action = "read"
                        follow["draft_resume_id"] = run.run_id
                if nested_review_dispatch:
                    follow["nested_review_dispatch"] = True
                with authority_guard(payload, action=effective_action, **follow):
                    if local_only:
                        return invoke()
                # The worker synchronously reauthorizes dispatch and mutations.
                # Preserve consent identity across HTTP, never the DB row locks.
                with owner_operation_scope(payload):
                    return invoke()
            except WebsiteAuthorityError as exc:
                return Response(exc.as_dict(), status=exc.status)
        return wrapped
    return decorate


class WebsiteConnectionView(APIView):
    """Read or explicitly bind the selected company's website repository."""

    def get(self, request):
        context, config, error = _context(request)
        if error:
            return error
        from .website_journey import journey_for_context
        from .website_status import add_status
        from .website_readiness import founder_payload
        payload = {"websiteConnection": summary_for(config, company_id=context.company.pk), "websiteJourney": journey_for_context(context, config, owner_view=True),
                   "websiteReadiness": founder_payload(config)}
        return Response(add_status(payload, context, config, journey=payload["websiteJourney"]))

    def post(self, request):
        context, config, error = _context(request)
        if error:
            return error
        try:
            from .website_goal_audit import observe_owner_http
            observe_owner_http(request, context, config, action="connection:bind")
            connection = bind_website(config, user=request.user,
                repo=request.data.get("githubRepo") or request.data.get("github_repo") or config.github_repo,
                app_root=request.data.get("appRoot", ""), branch=request.data.get("branch", ""),
                site_url=request.data.get("siteUrl", ""), expected=request.data)
            return Response({"websiteConnection": summary_for(config, company_id=context.company.pk), **contract_for(connection)})
        except WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=exc.status)


def _disconnect(context, config, request):
    """The press of an app from before the new path. A website that is looked after there leaves the new way."""
    from website_adapter import on_new_path
    if not on_new_path(getattr(config, "website_connection", None)):
        from .website_disconnect import start_disconnect
        return start_disconnect(config, user=request.user, data=dict(request.data))
    from website_adapter import leaving
    try:
        leaving.press(context.organization, request.user, does=leaving.TAKE_OUT if request.data.get("remove_setup") is True else leaving.KEEP)
    except leaving.CantLeave as why:
        raise WebsiteAuthorityError("website_connection_changed", why.words, status=why.status) from None
    return None


class WebsiteConnectionActionView(APIView):
    """Independent pause/disconnect/reconnect/reset/cleanup consent actions."""

    def post(self, request, action):
        if action not in {"prepare", "pause", "disconnect", "reconnect", "reset", "cleanup", "purge", "cancel-operation", "reconcile", "verify-access", "verify", "custom-contract", "ci-attestation", "github-revoke", "verify-cleanup", "readiness-check"}:
            return Response({"code": "invalid_connection_action", "detail": "Unknown website action."}, status=400)
        context, config, error = _context(request)
        if error:
            return error
        try:
            revision = request.data.get("configuration_revision")
            reviewed_reset = action == "reset" and any(key in request.data for key in (
                "recheck", "reset_review", "destination", "review_only", "restore_schedule"))
            if action != "disconnect" and not reviewed_reset and revision is not None and config.website_connection and str(revision) != str(config.website_connection.configuration_version):
                raise WebsiteAuthorityError("website_configuration_changed", "Refresh the current website settings before changing them.")
            key = str(request.headers.get("Idempotency-Key") or request.data.get("idempotency_key") or request.data.get("client_request_id") or uuid.uuid4())
            if action == "purge" and request.data.get("preserve_published_articles", True) is not True:
                raise WebsiteAuthorityError("published_content_review_required", "Published articles require a separately reviewed removal proposal.")
            from .website_goal_audit import observe_owner_http
            if action != "prepare" and not reviewed_reset and not (action == "github-revoke" and request.data.get("phase", "plan") == "plan"):
                observe_owner_http(request, context, config, action="connection:" + action)
            import website_adapter
            connection = getattr(config, "website_connection", None)
            if action == "disconnect":
                operation = _disconnect(context, config, request)
            elif action != "github-revoke" and website_adapter.on_new_path(connection):
                from website_adapter.connecting import older_button
                operation = None
                older_button(connection, request.user, action)
            elif reviewed_reset:
                from .website_reset import request_reset
                operation = request_reset(config, context=context, user=request.user, data=request.data,
                    key=request.headers.get("Idempotency-Key") or request.data.get("idempotency_key"))
                if isinstance(operation, dict):
                    return Response({"resetReview": operation})
            elif action == "prepare":
                if "restart_setup" in request.data:
                    from .website_setup_restart import restart
                    operation = restart(config, expected=dict(request.data), company_id=context.company.pk,
                        user=request.user, submitted=request.data["restart_setup"])
                elif "refresh_setup" in request.data:
                    from .website_setup_refresh import refresh
                    operation = refresh(config, expected=dict(request.data), company_id=context.company.pk,
                        user=request.user, submitted=request.data["refresh_setup"])
                else:
                    from .website_prepare import advance_prepare, start_prepare
                    operation = start_prepare(config, expected=dict(request.data), company_id=context.company.pk,
                        user=request.user, retry=True, target=request.data.get("goal_target", "ready"), consent=request.data.get("setup_consent"))
                    advance_prepare(operation.pk)
                    operation.refresh_from_db()
                observe_owner_http(request, context, config, action="connection:prepare", initial_setup=True, operation=operation)
            elif action == "github-revoke":
                from .website_github_revocation import revocation_plan, apply_revocation
                if request.data.get("phase", "plan") == "plan":
                    return Response({"githubRevocation": revocation_plan(request.user)})
                if request.data.get("phase") != "apply":
                    raise WebsiteAuthorityError("github_revocation_phase_invalid", "Choose plan or apply.", status=422)
                operation = apply_revocation(request.user, config, data=request.data, idempotency_key=key)
                if isinstance(operation, dict):
                    return Response({"githubRevocation": operation["githubRevocation"], "receipt": operation})
            elif action == "readiness-check":
                # Queue one verify-only check of the current commit (website_readiness_rules).
                from .website_readiness_rules import request_manual_check
                operation = request_manual_check(config)
            elif action == "verify-cleanup":
                from .website_cleanup_verification import verify_cleanup_deployment
                operation = verify_cleanup_deployment(config, data=request.data)
            elif action in {"custom-contract", "ci-attestation"}:
                from .website_support import owner_support_operation
                operation = owner_support_operation(context, config, action=action, data=dict(request.data), user=request.user)
            elif action == "cancel-operation":
                from .website_operations import cancel_operation
                operation = cancel_operation(config, data=request.data, idempotency_key=key)
            elif action in {"verify-access", "verify", "reconcile"}:
                current = config.website_connection
                expected = connection_contract(request.data)
                if current is None or expected != connection_contract(contract_for(current)):
                    # repository_id is optional on owner consent tuples.
                    if current is None or not expected or any(connection_contract(contract_for(current)).get(k) != v for k, v in expected.items()):
                        raise WebsiteAuthorityError("website_connection_changed", "Refresh the current website connection.")
                from .vibe_marketing_views import _article_capabilities_for_context
                _article_capabilities_for_context(context, config, force=True)
                if action == "verify":
                    from .website_verification import verify_live_deployment
                    from .website_support import current_verification_data
                    verification = dict(request.data) if request.data.get("evidence_digest") else current_verification_data(config, dict(request.data))
                    operation = verify_live_deployment(config, data=verification)
                else:
                    operation = None
                if action == "reconcile":
                    from .website_reconciliation import process_website_connection_operations
                    process_website_connection_operations(limit=5, connection_id=current.pk)
            elif action == "cleanup" and (request.data.get("approve_cleanup") is True or request.data.get("approved") is True):
                from .website_reconciliation import approve_cleanup_proposal
                operation = approve_cleanup_proposal(config, user=request.user, data=request.data)
            elif action == "reconnect":
                current = config.website_connection
                if current is None:
                    from .website_connection_codes import not_connected
                    raise not_connected("Select a website repository first.")
                bind_website(config, user=request.user, repo=current.github_repo, app_root=current.app_root,
                    branch=current.branch, site_url=current.site_url, reconnect=True, expected=request.data,
                    repository_id=current.repository_id)
                from .website_prepare import start_prepare, advance_prepare
                config.refresh_from_db()
                # A connected website keeps its generation and saved preparation,
                # so retry that preparation as "prepare" does instead of returning
                # one that stalled waiting for this reconnect.
                operation = start_prepare(config, company_id=context.company.pk, user=request.user, retry=True)
                advance_prepare(operation.pk)
                operation.refresh_from_db()
            else:
                operation = transition_connection(config, action=action, expected=request.data,
                    idempotency_key=key)
            config.refresh_from_db()
            from .website_journey import journey_for_context
            from .website_operations import operation_summary
            from .website_status import add_status
            from .website_readiness import founder_payload
            payload = {"websiteConnection": summary_for(config, company_id=context.company.pk), "websiteJourney": journey_for_context(context, config, owner_view=True),
                "operation": operation_summary(operation) if operation else None, "websiteReadiness": founder_payload(config)}
            return Response(add_status(payload, context, config, journey=payload["websiteJourney"]))
        except WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=exc.status)


class WebsiteConnectionOperationView(APIView):
    """Read a receipt only within the explicitly selected founder company."""

    def get(self, request, operation_id):
        context, config, error = _context(request)
        if error:
            return error
        from .website_models import WebsiteConnectionOperation
        from .website_operations import operation_summary
        operation = WebsiteConnectionOperation.objects.filter(pk=operation_id, connection__organization=context.organization).first()
        if operation is None or operation.action in {"goal-usage", "goal-alert", "usage-refresh", "article-recheck"}:
            return Response({"detail": "Operation not found."}, status=404)
        return Response({"operation": operation_summary(operation)})


class WebsiteCostUsageView(APIView):
    """Read recorded accounting for an explicitly selected authorized company."""

    def get(self, request):
        context, config, error = _context(request)
        if error:
            return error
        from . import website_cost_ledger as ledger
        if not ledger.enabled():
            return Response({"detail": "Accounting not available."}, status=404)
        goal_id = request.query_params.get("goal_id")
        if goal_id is not None:
            try:
                parsed = str(uuid.UUID(goal_id))
                if parsed != goal_id:
                    raise ValueError("Noncanonical goal ID")
            except (ValueError, AttributeError, TypeError):
                return Response({"detail": "Invalid goal ID."}, status=400)
        usage = ledger.read(company_id=context.company.pk, organization_id=context.organization.pk, goal_id=goal_id)
        from .founder_journey_cohort import is_new_journey
        if not getattr(getattr(request, "user", None), "is_staff", False) and is_new_journey(context.organization, config):
            # P1.11 (IF-P1-18): founders on the new journey see counts and
            # points only; USD, SHAs and operation ids are staff details.
            usage = founder_cost_usage(usage)
        return Response({"usage": usage}, headers={"Cache-Control": "private, no-store"})


_SHA_VALUE = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")
_OPERATION_ID_KEYS = frozenset({"goalid", "goal_id", "operationid", "operation_id", "goaloperationid", "goal_operation_id"})


def founder_cost_usage(value):
    """A copy of a cost-usage payload without USD amounts, SHAs or operation UUIDs.

    Keys naming a USD amount (``model_usd``), a SHA (``*sha``) or an operation
    id (``goalId``, ``operationId``) are dropped, as is any string value that is
    a 40- or 64-character hex digest. Counts, coverage and points are kept.
    """
    if isinstance(value, dict):
        kept = {}
        for key, item in value.items():
            name = str(key).lower()
            if name.startswith("usd") or name.endswith("usd") or "_usd" in name or name.endswith("sha") or name in _OPERATION_ID_KEYS:
                continue
            if isinstance(item, str) and _SHA_VALUE.fullmatch(item):
                continue
            kept[key] = founder_cost_usage(item)
        return kept
    if isinstance(value, list):
        return [founder_cost_usage(item) for item in value if not (isinstance(item, str) and _SHA_VALUE.fullmatch(item))]
    return value


SETUP_OWNER_APPROVAL_MODULE = "content_factory.website_setup_owner_approval"


def setup_owner_approval_hooks():
    """The owner-click module (IF-P1-17), or None while it is not installed.

    None means every caller keeps today's setup approve and merge path. Only a
    missing module counts as absent; an error inside the module is raised.
    """
    try:
        return importlib.import_module(SETUP_OWNER_APPROVAL_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name not in {SETUP_OWNER_APPROVAL_MODULE, "content_factory"}:
            raise
        return None


def setup_owner_approval_snapshot(organization):
    """The marker's ``setupApproval`` and ``publishAutomatically`` before an owner click.

    :func:`restore_setup_owner_approval` puts them back when Content Factory
    then rejects the approve, so a failed approve never leaves "Publish
    automatically" on or an ``auto`` receipt for a run that was not approved.
    """
    from .founder_journey_cohort import read_marker
    marker = read_marker(organization) or {}
    return {"setup_approval": marker.get("setupApproval"), "publish_automatically": marker.get("publishAutomatically")}


def setup_approve_rejected(remote_data) -> bool:
    """True when this setup approve was definitely refused, or definitely never sent.

    Definite refusals: a setup pull request that could not be created, a
    400/404/409/422 from Content Factory, and an error raised before anything
    was sent. Every other failed answer leaves the outcome unknown
    (:func:`setup_approve_outcome_unknown`) and is not a refusal.
    """
    if remote_data.get("status") == "setup_pr_create_failed":
        return True
    if setup_approve_outcome_unknown(remote_data):
        return False
    remote_status_code = int(remote_data.get("content_factory_status_code") or 0)
    return remote_status_code in {400, 404, 409, 422} or bool(remote_data.get("error"))


def setup_approve_outcome_unknown(remote_data) -> bool:
    """True when Content Factory may have accepted this approve although no usable answer arrived.

    A read timeout, a dropped connection, a gateway error or a server error
    says nothing about the approve itself: Content Factory opens the pull
    request inside that call and can finish after we stop listening (mlai.au,
    10 Dec 2026). The owner's click stands and the run's next status read
    shows what happened. A request that never left (``content_factory_request_unsent``)
    is not unknown: nothing can come of it.
    """
    if not isinstance(remote_data, dict) or remote_data.get("status") == "setup_pr_create_failed":
        return False
    if remote_data.get("content_factory_request_unsent"):
        return False
    remote_status_code = int(remote_data.get("content_factory_status_code") or 0)
    return (bool(remote_data.get("content_factory_transport_error")) or remote_status_code >= 500
            or remote_status_code in {408, 425, 429})


def restore_setup_owner_approval(organization, snapshot):
    """Put back the owner-click keys :func:`setup_owner_approval_snapshot` saw (no other key changes)."""
    from .founder_journey_cohort import update_marker
    update_marker(organization, setup_approval=snapshot.get("setup_approval"),
                  publish_automatically=snapshot.get("publish_automatically"))


class WebsiteConnectionAuthorizeView(APIView):
    """Check a worker's exact consent tuple; a denial never supplies credentials."""

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        try:
            action = str(request.query_params.get("action") or "read")
            if action not in {"worker_cleanup", "restoration", "restoration_read", "cancel_operation", "cancel_receipt"}:
                from .website_connections import require_run_not_stopped
                require_run_not_stopped(dict(request.query_params.items()))
            binding = dict(request.query_params.items())
            guard_action = "read" if action in {"ci_attestation", "verified_setup_recovery"} else action
            from .website_operations import plain_recovery_read
            check = {"recovery_read": True} if (
                request.method == "GET" and plain_recovery_read(request.query_params)) else {}
            with authority_guard(binding, action=guard_action, **check) as connection:
                if action not in {"worker_cleanup", "restoration", "restoration_read", "cancel_operation", "cancel_receipt"}:
                    require_run_not_stopped(dict(request.query_params.items()), lock=True)
                if action == "ci_attestation":
                    from .website_verification import ci_attestation_for
                    return Response(ci_attestation_for(connection, binding, query=True))
                if action == "verified_setup_recovery":
                    from .staff_verified_setup_recovery import CHILD, authorized_child
                    marker = authorized_child(connection, binding)
                    return Response({"allowed": True, **contract_for(connection), "authorized_action": action,
                        "permission_mode": "read", "expected_source_sha": binding["expected_source_sha"],
                        **{field: marker[field] for field in ("operation_id", "operation_attempt", "deletion_epoch")},
                        CHILD: marker})
                portable = request.query_params.get("action") == "portable"
                from .website_operations import deletion_epoch
                from .website_connections import current_nested_review_scope

                from .website_nested_review import setup_public_origin

                nested = current_nested_review_scope()
                render_scope = setup_public_origin(connection) if action in {"setup", "preview"} else {}
                recheck = getattr(connection, "_article_recheck_binding", None) if action == "read" else None
                if recheck and connection.app_root:
                    from .website_nested_review import scope_for
                    nested = scope_for(connection)
                return Response({"allowed": True, **contract_for(connection), "state": connection.state,
                    **({"default_branch": nested["branch"], "nested_model_led_review": nested} if nested else {}),
                    **({"setup_public_origin": render_scope} if render_scope else {}),
                    **({"article_recheck_binding": recheck} if recheck else {}),
                    "operation_id": request.query_params.get("operation_id"), "operation_attempt": request.query_params.get("operation_attempt", 1),
                    "deletion_epoch": deletion_epoch(connection), "authorized_action": action,
                    "permission_mode": "none" if portable else "read", "capabilities": {} if portable else connection.capabilities,
                    "expected_source_sha": str(request.query_params.get("expected_source_sha") or request.query_params.get("source_sha") or request.query_params.get("repo_head_sha") or "").lower()})
        except WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=exc.status)
        except OperationalError as exc:
            # PostgreSQL aborted the transaction. A new request must check consent again.
            if getattr(exc.__cause__, "sqlstate", None) not in {"40P01", "40001"}:
                raise
            return Response({
                "allowed": False, "code": "CONNECTION_SERVICE_TRANSIENT", "retryable": True,
                "message": "Website authorization was interrupted. Retry the authorization check.",
            }, status=503)


class WebsiteMutationView(APIView):
    """Persist validated write ownership, idempotently and under the consent fence."""

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        from .website_contract import SHA_PATTERN, evidence_digest, safe_repository_path
        from .website_models import WebsiteRepositoryMutation
        data = sanitized_evidence(dict(request.data))
        try:
            authority = {**data, "expected_source_sha": data.get("expected_source_sha") or data.get("base_sha")}
            # Ledger state describes a Git effect, not a workflow callback.
            # Preserve it in the receipt without treating proposed/applied as
            # a request to transition the original workflow operation.
            authority.pop("status", None)
            mutation_id = str(data.get("mutation_id") or data.get("operation_id") or "").strip()
            if not data.get("mutation_id"):
                # Historical operation_id was a patch hash. Preserve that key
                # while deriving any workflow fence from the saved run.
                authority.pop("operation_id", None)
            from .reviewed_article_pr_worker import mutation_guard
            with mutation_guard(authority, data) as connection:
                operation_id = mutation_id
                files = data.get("files")
                if not operation_id or len(operation_id) > 160 or not SHA_PATTERN.fullmatch(str(data.get("base_sha") or "")) or not isinstance(files, list) or len(files) > 1000:
                    raise WebsiteAuthorityError("invalid_mutation_ledger", "An operation ID, exact base SHA and file ledger are required.", status=400)
                allowed_fields = {"path", "kind", "ownership", "before_sha256", "after_sha256", "before_blob_sha", "after_blob_sha", "retained_dependencies", "operation", "before_mode", "after_mode"}
                for entry in files:
                    if not isinstance(entry, dict):
                        raise WebsiteAuthorityError("invalid_mutation_ledger", "Each file needs explicit ownership.", status=400)
                    if set(entry) - allowed_fields:
                        raise WebsiteAuthorityError("invalid_mutation_ledger", "File evidence accepts hashes and ownership, never source bytes.", status=400)
                    entry["path"] = safe_repository_path(entry.get("path"))
                    for hash_key in ("before_sha256", "after_sha256"):
                        value = entry.get(hash_key)
                        if value and (not isinstance(value, str) or len(value) != 64 or not all(char in "0123456789abcdefABCDEF" for char in value)):
                            raise WebsiteAuthorityError("invalid_mutation_ledger", "File evidence needs SHA-256 content hashes.", status=400)
                    for hash_key in ("before_blob_sha", "after_blob_sha"):
                        if entry.get(hash_key) and not SHA_PATTERN.fullmatch(str(entry[hash_key])):
                            raise WebsiteAuthorityError("invalid_mutation_ledger", "File evidence needs exact Git blob identities.", status=400)
                    if entry.get("ownership") not in {"created", "shared", "modified"}:
                        raise WebsiteAuthorityError("invalid_mutation_ledger", "Each file needs explicit ownership.", status=400)
                if len(str(data.get("status") or "")) > 32 or len(str(data.get("branch") or "")) > 255 or len(str(data.get("run_id") or "")) > 100 or len(str(data.get("pr_url") or "")) > 1000:
                    raise WebsiteAuthorityError("invalid_mutation_ledger", "Mutation metadata exceeds its supported limits.", status=400)
                if data.get("head_sha") and not SHA_PATTERN.fullmatch(str(data["head_sha"])):
                    raise WebsiteAuthorityError("invalid_mutation_ledger", "Mutation head needs an exact commit SHA.", status=400)
                defaults = {key: data.get(key, "") for key in ("base_sha", "head_sha", "branch", "pr_url", "run_id")}
                defaults.update(connection=connection, generation=connection.generation, files=files,
                    patch_digest=evidence_digest(files), status=str(data.get("status") or "proposed"))
                # Namespacing prevents a caller in one tenant claiming another's
                # operation key, while retries preserve the same ledger identity.
                key = f"{connection.pk}:{operation_id}"
                row, created = WebsiteRepositoryMutation.objects.get_or_create(operation_id=key, defaults=defaults)
                if not created and (row.patch_digest != defaults["patch_digest"] or row.base_sha != defaults["base_sha"]):
                    raise WebsiteAuthorityError("mutation_identity_conflict", "This operation already records a different patch.")
                if not created:
                    for key in ("head_sha", "pr_url", "branch", "status"):
                        if data.get(key) and not (key == "status" and row.status == "applied" and data[key] != "applied"):
                            setattr(row, key, data[key])
                    row.save(update_fields=["head_sha", "pr_url", "branch", "status", "updated_at"])
                from .article_publication_observation import register_intent
                intent_id = register_intent(connection, row, data)
                return Response({"id": str(row.pk), "created": created, "patch_digest": row.patch_digest,
                    **({"article_publication_intent_id": intent_id} if intent_id else {})}, status=201 if created else 200)
        except WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=exc.status)
