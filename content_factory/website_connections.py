"""Website lifecycle authority shared by browser, service and scheduler paths."""
from .website_contract import RunCommandConflict


from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import hashlib
import logging
import re
import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.response import Response

from organizations.models import Organization
from .models import OrganizationContentConfig
from .website_models import (
    WebsiteConnection, WebsiteConnectionOperation, WebsiteConnectionTarget,
    WebsiteRepositoryMutation, WebsiteScanSnapshot, WebsiteTemplateRevision,
)
from .website_contract import (
    CAPABILITY_KEYS, CONNECTION_FIELDS, WebsiteAuthorityError, connection_contract,
    evidence_digest, safe_repository_path, sanitized_evidence, template_validation,
    validate_authority,
)
from .portable_drafts import REPOSITORY_CONFIG_FIELDS, portable_run_update_allowed

logger = logging.getLogger(__name__)


# Folder spellings that mean "the whole repository" (finding D-09).
ROOT_FOLDER_SPELLINGS = frozenset({".", "./", "/"})

REPOSITORY_WORKFLOWS = frozenset({
    "repo_scan", "content_factory_scan", "article_system_setup", "direct_generate",
    "confirmed_topic", "article_revision", "publish_article", "article_publish",
    "publish_bundle", "component_revision", "article_generation", "scaffold_articles",
})


_owner_contract = ContextVar("website_owner_contract", default=None)
_authority_depth = ContextVar("website_authority_depth", default=0)
_verified_heads = ContextVar("website_verified_heads", default=frozenset())
_verified_native_targets = ContextVar("website_verified_native_targets", default=frozenset())
_nested_review_scope = ContextVar("website_nested_review_scope", default=None)


def current_nested_review_scope():
    """Expose only the app-folder grant of the currently guarded operation."""
    return _nested_review_scope.get() or {}
_backend_provider_scope = ContextVar("website_backend_provider_scope", default=None)
_nested_setup_merge_intent = ContextVar("website_nested_setup_merge_intent", default=None)


@contextmanager
def nested_setup_merge_intent(run, pr_number, sha):
    """Carry the reviewed PR identity only during the explicit publish request."""
    marker = _nested_setup_merge_intent.set((run.pk, pr_number, sha))
    try:
        yield
    finally:
        _nested_setup_merge_intent.reset(marker)


@contextmanager
def owner_operation_scope(payload):
    """Retain the reviewed identity across remote calls without retaining locks."""
    token = _owner_contract.set(dict(payload))
    try:
        yield
    finally:
        _owner_contract.reset(token)


def extend_owner_operation_contract(fields):
    """Carry a newly reserved operation through subsequent local persistence."""
    if _owner_contract.get() is not None:
        _owner_contract.set({**_owner_contract.get(), **fields})


def owner_operation_contract():
    """Return the original reviewed identity, never today's replacement binding."""
    return dict(_owner_contract.get() or {})


def owner_write_guard(payload=None):
    """Fence a local persistence phase after remote work against revocation."""
    original = payload if payload is not None else owner_operation_contract()
    return authority_guard(original, action="read") if connection_contract(original) else nullcontext()


def guarded_local_run_write(method):
    """Guard local-only run projection helpers, including background poll writes."""
    @wraps(method)
    def wrapped(*args, **kwargs):
        run = kwargs.get("run") or (args[0] if args else None)
        payload = scoped_run_contract(run) if run is not None else owner_operation_contract()
        try:
            with owner_write_guard(payload):
                return method(*args, **kwargs)
        except WebsiteAuthorityError:
            if owner_operation_contract():
                raise
            if run is not None and getattr(run, "pk", None):
                run.refresh_from_db()
            return run
    return wrapped


def read_setup_merge_pull(connection, number):
    """Read a historical setup PR with the original repository's read scope."""
    from integrations import http_client
    from integrations.services.github_app import create_installation_access_token
    try:
        credential = create_installation_access_token(installation_id=connection.installation_id,
            repository=connection.github_repo, repository_id=connection.repository_id, permission_mode="read")
        response = http_client.get(f"https://api.github.com/repos/{connection.github_repo}/pulls/{number}",
            headers={"Authorization": f"Bearer {credential.token}", "Accept": "application/vnd.github+json"}, timeout=(3, 15))
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid GitHub payload shape")
        return payload
    except Exception as exc:
        from .website_github_failure import github_failure
        raise github_failure(exc, legacy_code="github_source_unavailable", legacy_message="GitHub could not verify the setup merge. Retry when GitHub is available.", legacy_retryable=True, source=True) from exc


@contextmanager
def setup_merge_observation_guard(run):
    """Fence provider-proven merge metadata without promoting source readiness.

    Merging changes the source pinned by the setup run. Only this historical
    observation omits that source pin; the saved request and every mutation,
    generation and integration-verification guard retain their original pin.
    """
    from .website_contract import SHA_PATTERN
    original = scoped_run_contract(run)
    if not connection_contract(original):
        if OrganizationContentConfig.objects.filter(organization__domain__iexact=run.domain,
                website_connection__isnull=False).exists():
            # B12: a run without saved consent on a connected site is not a
            # disconnect; retrying cannot help and there is nothing to reconnect.
            raise WebsiteAuthorityError("invalid_connection_contract", "This setup has no original website consent.")
        yield None
        return
    if run.workflow != "article_system_setup":
        raise WebsiteAuthorityError("setup_merge_observation_required", "Only setup merge metadata can be observed.")
    result = run.result or {}
    setup = result.get("article_system_setup") or {}
    url = str(result.get("pr_url") or result.get("prUrl") or setup.get("pr_url") or setup.get("prUrl") or "")
    match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/([1-9][0-9]*)", url)
    if not match or match[1].casefold() != run.github_repo.casefold():
        raise WebsiteAuthorityError("setup_merge_identity_changed", "The saved setup PR does not match this repository.")
    number = int(match[2])
    if any(str(value) != str(number) for value in (
            result.get("pr_number"), result.get("prNumber"), setup.get("pr_number"), setup.get("prNumber")) if value not in (None, "")):
        raise WebsiteAuthorityError("setup_merge_identity_changed", "The saved setup PR number changed.")
    # Build an explicit metadata scope, never flatten nested source aliases back
    # into it or replace the saved connection with today's selected connection.
    keys = {*CONNECTION_FIELDS, "connection_id", "connectionId", "connectionGeneration",
        "repositoryId", "connectionTargetId", "domain", "github_repo", "app_root", "branch",
        "configuration_revision", "operation_id", "operation_attempt", "deletion_epoch", "actor_id"}
    payload = {key: value for key, value in original.items() if key in keys}
    payload["run_id"] = run.run_id
    request_digest = evidence_digest(run.run_request or {})
    with authority_guard(payload, action="read") as connection:
        if any(str(original.get(key, "")) != str(getattr(connection, key)) for key in ("app_root", "branch")):
            raise WebsiteAuthorityError("website_repository_changed", "The saved application or branch changed.")
        snapshot = (connection.generation, connection.configuration_version, connection.state,
            connection.installation_id, connection.authorized_by_id)
    require_unlocked_remote_call()
    pull = read_setup_merge_pull(connection, number)
    if not isinstance(pull, dict):
        raise WebsiteAuthorityError("setup_merge_identity_changed", "GitHub did not return a setup PR receipt.")
    base = pull.get("base") or {}
    head = pull.get("head") or {}
    if not isinstance(base, dict) or not isinstance(head, dict):
        raise WebsiteAuthorityError("setup_merge_identity_changed", "GitHub did not return the setup repository identity.")
    repositories = [base.get("repo") or {}, head.get("repo") or {}]
    if (pull.get("merged") is not True or pull.get("number") != number
            or str(pull.get("html_url") or "").casefold() != url.casefold()
            or not SHA_PATTERN.fullmatch(str(pull.get("merge_commit_sha") or ""))
            or not SHA_PATTERN.fullmatch(str(head.get("sha") or ""))
            or base.get("ref") != connection.branch
            or any(not isinstance(repo, dict) or repo.get("id") != connection.repository_id
                or str(repo.get("full_name") or "").casefold() != connection.github_repo.casefold() for repo in repositories)):
        raise WebsiteAuthorityError("setup_merge_identity_changed", "GitHub did not confirm this repository's saved setup merge.")
    receipt = {"number": number, "merged": True, "html_url": url,
        "merge_commit_sha": pull["merge_commit_sha"], "head_sha": head["sha"],
        "repository_id": connection.repository_id, "base_ref": base["ref"]}
    with authority_guard(payload, action="read") as current:
        if snapshot != (current.generation, current.configuration_version, current.state,
                current.installation_id, current.authorized_by_id):
            raise WebsiteAuthorityError("website_connection_changed", "Website authority changed while observing the merge.")
        from workflow_runs.models import ContentFactoryRun
        locked = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        if (evidence_digest(locked.run_request or {}) != request_digest
                or evidence_digest(locked.result or {}) != evidence_digest(result)):
            raise WebsiteAuthorityError("website_run_changed", "The saved setup changed while observing the merge.", retryable=True)
        run.refresh_from_db()
        yield receipt


def guarded_setup_merge_observation(method):
    """Limit source-independent persistence to verified setup merge metadata."""
    @wraps(method)
    def wrapped(*args, **kwargs):
        run = kwargs.get("run") or args[0]
        try:
            with setup_merge_observation_guard(run) as receipt:
                if receipt is not None and method.__name__ == "_apply_setup_merge_result":
                    kwargs["merge_response"] = {"source": "github_pr_status", "pull": receipt,
                        "sha": receipt["merge_commit_sha"]}
                return method(*args, **kwargs)
        except WebsiteAuthorityError as exc:
            logger.info("setup_merge_observation_denied run_id=%s code=%s", run.run_id, exc.code)
            if owner_operation_contract():
                raise
            run.refresh_from_db()
            return run
    return wrapped


def require_unlocked_remote_call():
    """Reject a cross-service call that could reenter our authority transaction."""
    explicit_transactions = [block for block in transaction.get_connection().atomic_blocks
        if not getattr(block, "_from_testcase", False)]
    if _authority_depth.get() or explicit_transactions:
        raise RuntimeError("Content Factory HTTP must run outside database transactions")


def contract_for(connection):
    """Project only non-secret identifiers for a worker operation."""
    return {
        "website_connection_id": str(connection.pk),
        "connection_generation": connection.generation,
        "repository_id": connection.repository_id,
        "github_repo": connection.github_repo,
        "app_root": connection.app_root, "branch": connection.branch,
        "domain": connection.organization.domain,
    }


def summary_for(config, *, company_id=None):
    """Canonical UI capability summary; null means legacy, false means denied."""
    connection = getattr(config, "website_connection", None) if config else None
    if connection is None:
        return None
    capabilities = {key: bool((connection.capabilities or {}).get(key)) for key in CAPABILITY_KEYS}
    if connection.state != "connected":
        capabilities["publishingReady"] = False
    if connection.state not in {"connected", "paused"}:
        capabilities = {key: False for key in CAPABILITY_KEYS}
        actions = ["reconnect"]
    else:
        actions = ["scan", "disconnect", "reset"]
        if connection.state == "connected":
            actions.append("setup")
        if capabilities["generationReady"]:
            actions.append("generate")
        if capabilities["previewSupported"]:
            actions.append("preview")
        if capabilities["publishingReady"]:
            actions.append("publish")
        actions.append("pause" if connection.state == "connected" else "reconnect")
    if connection.repository_mutations.exists():
        actions.append("cleanup")
    selected = connection.targets.filter(generation=connection.generation, target_key=config.default_publish_target_id).first() if config.default_publish_target_id else None
    from .website_content_files import has_static_deployment_proof
    from . import website_model_led_setup as model_led
    from .website_setup_merge_proof import provisional_target_pending
    if selected and (provisional_target_pending(config, selected)
                     or (selected.adapter == "static_dropin_v1" and not has_static_deployment_proof(connection, selected))
                     or (selected.adapter == model_led.ADAPTER and not model_led.verified_target(connection, selected))):
        capabilities.update(generationReady=False, publishingReady=False)
        actions = [action for action in actions if action not in {"generate", "publish"}]
    custom_target = bool(selected and selected.adapter == "custom_contract_v1")
    custom_certified = bool(custom_target and selected.capabilities.get("adapterCertified") and selected.source_sha == connection.verified_sha)
    from .website_nested_review import verified_article_target
    nested_certified = verified_article_target(connection, selected)
    if custom_target:
        # Keep build/preview support while requiring an implemented publisher.
        capabilities.update(generationReady=False, publishingReady=False)
        actions = [action for action in actions if action not in {"generate", "publish"}]
    target_blocked = not (custom_certified or nested_certified) and (connection.app_root or any(item.get("code") in {"APPLICATION_ROOT_VERIFICATION_REQUIRED", "SETUP_BRANCH_VERIFICATION_REQUIRED"} for item in connection.blockers))
    if target_blocked:
        from .website_nested_review import scope_for

        capabilities.update(publishingReady=False, previewSupported=False)
        blocked = {"publish", "preview"} if scope_for(connection) else {"setup", "publish", "preview"}
        actions = [action for action in actions if action not in blocked]
    from .website_repository_identity import ACCESS_BLOCKER, has_pausing_blocker
    if connection.state in {"connected", "paused"} and has_pausing_blocker(connection):
        # Moved where MLAI can't see it, or archived: keep the connection and
        # its setup, hold changes, and offer GitHub access as the next step.
        capabilities.update(publishingReady=False, previewSupported=False)
        actions = [action for action in actions if action not in {"setup", "publish", "preview"}]
        if any(item.get("code") == ACCESS_BLOCKER for item in connection.blockers) and "reconnect" not in actions:
            actions.append("reconnect")
    # The stored deletion epoch must outlive every reset. Once a target in
    # this generation verifies, the old deletion is no longer a user blocker.
    blockers = connection.blockers
    if (selected and selected.verified_at and connection.verified_sha == selected.source_sha
            and capabilities["publishingReady"]):
        blockers = [row for row in blockers if row.get("code") != "website_data_deleted"]
    latest = connection.operations.exclude(action__in=["goal-usage", "goal-alert", "usage-refresh", "article-recheck"]).order_by("-created_at").first()
    summary = {
        "latestOperation": {"id": str(latest.pk), "action": latest.action, "state": latest.state, "receipt": latest.receipt} if latest else None,
        "connectionId": str(connection.pk), "connectionGeneration": connection.generation,
        "companyId": str(company_id) if company_id else None,
        "repositoryId": connection.repository_id, "githubRepo": connection.github_repo,
        "appRoot": connection.app_root, "branch": connection.branch, "siteUrl": connection.site_url,
        "status": connection.state, "capabilities": capabilities, "allowedActions": actions,
        "blockers": blockers, "verifiedSha": connection.verified_sha or None,
        "scannedSha": getattr(config, "last_scanned_sha", "") or None, "observedSha": observed_source_sha(connection) or None,
        "configurationVersion": connection.configuration_version,
    }

    from .website_rollout import apply_repository_write_policy
    return apply_repository_write_policy(summary, domain=connection.organization.domain)


def _payload_with_context(data):
    payload = dict(data or {})
    for nested_key in ("run_request", "request"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            nested_contract = connection_contract(nested)
            explicit = connection_contract(payload)
            if explicit and nested_contract and explicit != nested_contract:
                raise WebsiteAuthorityError("website_contract_conflict", "Conflicting website connection identities.")
            for key in (*CONNECTION_FIELDS, "operation_id", "operation_attempt", "deletion_epoch", "domain", "github_repo", "expected_source_sha", "source_sha", "repo_head_sha"):
                if key not in payload and key in nested:
                    payload[key] = nested[key]
    return payload


def observed_source_sha(connection):
    """Most recently observed selected-branch identity, independent of consent."""
    snapshot = connection.scan_snapshots.filter(generation=connection.generation, detector_version="github_head").order_by("-created_at").first()
    return snapshot.source_sha if snapshot else ""


def check_source_identity(connection, payload, *, required=False):
    """Deny stale source work without treating an ordinary push as disconnection."""
    from .website_contract import SHA_PATTERN
    expected = str(payload.get("expected_source_sha") or payload.get("source_sha") or payload.get("repo_head_sha") or payload.get("last_scanned_sha") or "")
    if expected and not SHA_PATTERN.fullmatch(expected):
        raise WebsiteAuthorityError("invalid_source_sha", "An exact source commit is required.", status=422)
    observed = observed_source_sha(connection)
    if required and observed and not expected:
        raise WebsiteAuthorityError("website_source_required", "Current source identity is required for this repository operation.")
    if observed and expected and expected != observed:
        # Webhooks can arrive out of order. Only GitHub's current selected ref
        # may supersede an observation; a worker cannot simply assert a new SHA.
        verified = (str(connection.pk), connection.generation, expected) in _verified_heads.get()
        if not verified:
            if transaction.get_connection().in_atomic_block:
                raise WebsiteAuthorityError("website_source_recheck_required", "Refresh source verification before writing.", retryable=True)
            verify_repository_head(connection, expected)
        WebsiteScanSnapshot.objects.create(connection=connection, generation=connection.generation,
            run_id=f"head-check:{uuid.uuid4()}", source_sha=expected, detector_version="github_head",
            fingerprint=evidence_digest({"source_sha": expected}), evidence={"source": "github_head_verification"})
    return expected


def read_repository_native_target(connection):
    """Read immutable identity and the provider's current default branch."""
    try:
        from integrations.services.github_connections import read_bound_repository
        response = read_bound_repository(connection, f"https://api.github.com/repos/{connection.github_repo}")
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid GitHub payload shape")
        return payload
    except Exception as exc:
        from .website_github_failure import github_failure
        raise github_failure(exc, legacy_code="github_source_unavailable", legacy_message="GitHub could not verify the current repository target. Retry when GitHub is available.", legacy_retryable=True, source=True) from exc


def verify_repository_native_target(connection):
    """Native mutation adapters currently support only the root/default branch.

    Inventory remains available for every selection. Comparing live branch names
    is necessary even when selected and default branches happen to share a SHA.
    """
    config = OrganizationContentConfig.objects.filter(website_connection=connection).first()
    selected = connection.targets.filter(generation=connection.generation, target_key=config.default_publish_target_id,
        adapter="custom_contract_v1", capabilities__adapterCertified=True).first() if config and config.default_publish_target_id else None
    if selected and selected.verified_at and selected.source_sha == connection.verified_sha:
        declared = str((selected.contract.get("custom_contract") or {}).get("app_root") or ".").strip("/")
        if ("" if declared == "." else declared) == connection.app_root:
            # This exact root/branch has a separately certified executable
            # contract. Provider source identity is still checked at mutations.
            return
    if connection.app_root:
        from .website_nested_review import verified_article_target, verify_repository
        selected = connection.targets.filter(generation=connection.generation,
            target_key=config.default_publish_target_id).first() if config and config.default_publish_target_id else None
        if verified_article_target(connection, selected):
            verify_repository(connection, read_repository_native_target(connection))
            return
        raise WebsiteAuthorityError("APPLICATION_ROOT_VERIFICATION_REQUIRED", "This application root can be scanned, but native website changes need an adapter verified for that root.")
    metadata = read_repository_native_target(connection)
    if metadata.get("id") != connection.repository_id:
        raise WebsiteAuthorityError("website_repository_changed", "The immutable GitHub repository identity changed.")
    if str(metadata.get("full_name") or "").casefold() != connection.github_repo.casefold():
        # Same repository under a new name or owner: refresh, do not stop.
        from .website_repository_identity import refresh_repository_name
        if not refresh_repository_name(connection, metadata.get("full_name")):
            raise WebsiteAuthorityError("website_repository_changed", "The immutable GitHub repository identity changed.")
    if not metadata.get("default_branch") or metadata["default_branch"] != connection.branch:
        raise WebsiteAuthorityError("SETUP_BRANCH_VERIFICATION_REQUIRED", "This branch can be scanned, but native website changes need an adapter verified for this selected branch.")


def verify_repository_head(connection, expected_sha):
    """Recheck GitHub's selected branch before promoting publication readiness."""
    from urllib.parse import quote
    from .website_contract import SHA_PATTERN
    try:
        from integrations.services.github_connections import read_bound_repository
        response = read_bound_repository(connection,
            f"https://api.github.com/repos/{connection.github_repo}/commits/{quote(connection.branch, safe='')}")
        response.raise_for_status()
        payload = response.json()
        from .website_github_failure import taxonomy_active
        if taxonomy_active() and (not isinstance(payload, dict) or not isinstance(payload.get("sha"), str) or not SHA_PATTERN.fullmatch(payload["sha"])):
            raise ValueError("Invalid GitHub source identity")
        current_sha = str(payload.get("sha") or "")
    except Exception as exc:
        from .website_github_failure import github_failure
        raise github_failure(exc, legacy_code="github_source_unavailable", legacy_message="GitHub could not verify the current repository source. Retry when GitHub is available.", legacy_retryable=True, source=True) from exc
    if current_sha != expected_sha:
        raise WebsiteAuthorityError("website_source_changed", "The repository changed since this verification. Verify the current source again.")
    return current_sha


def require_run_not_stopped(payload, *, lock=False):
    """Recheck saved user denial before a current run can authorize effects."""
    from workflow_runs.models import ContentFactoryRun
    from .run_ownership import WIRE_REQUEST_KEY, admitted_run_for_key, user_stop_intent
    wire = payload.get(WIRE_REQUEST_KEY)
    run = admitted_run_for_key(wire.get("dispatch_key"), lock=lock) if isinstance(wire, dict) else None
    query = ContentFactoryRun.objects.select_for_update() if lock else ContentFactoryRun.objects
    identifier = payload.get("run_id") or payload.get("job_id")
    if run is None and identifier:
        run = query.filter(run_id=identifier).first()
    if run is None and payload.get("operation_id"):
        try:
            op = WebsiteConnectionOperation.objects.filter(pk=payload["operation_id"]).first()
        except (TypeError, ValueError):
            op = None
        identifier = (op.payload or {}).get("run_id") if op else None
        if identifier:
            run = query.filter(run_id=identifier).first()
    if run is not None:
        from .run_terminal_settlement import terminal_execution_closed
        try:
            closed = terminal_execution_closed(run)
        except ValueError as exc:
            raise RunCommandConflict("run_execution_closed", "Review a new paid request before continuing this execution.") from exc
        if closed:
            raise RunCommandConflict("run_execution_closed", "Review a new paid request before continuing this execution.")
        if user_stop_intent(run):
            raise RunCommandConflict("run_stop_requested", "This run was denied. Review a new run before changing the website.")


@contextmanager
def authority_guard(data, *, action="read", domain="", github_repo="", require_selected=True,
                    require_current_head=False, follow_moved_preview=False, nested_review_dispatch=False,
                    draft_resume_id=None, recovery_read=False):
    """Verify provider evidence outside locks, then conditionally fence persistence.

    The second phase repeats consent and operation checks. A concurrent revoke,
    source observation or rebind invalidates the provider snapshot before any
    local write. A provider read never grants a transferable mutation lease.

    ``follow_moved_preview`` is for the owner's own preview retry only. With
    the source follow switch on, a site commit newer than the run's pin does
    not refuse it: Content Factory finds the moved branch when it lays the
    preview commit, re-pins the run through ``source_repin.repin_source``
    (which checks the current head itself) and builds on the new commit.
    Refusing here stranded a draft whose site was fixed after its build
    failed (La Vie run 30c8dadc, 20 Nov 2026).
    """
    from .website_operations import validate_operation
    from .website_rollout import require_repository_write_policy
    from .website_contract import SHA_PATTERN
    from . import website_nested_review
    payload = _payload_with_context(data)
    if action in {"setup", "publish", "merge", "config_write", "preview"}:
        require_run_not_stopped(payload)
    inventory = payload.get("repository_inventory") if isinstance(payload.get("repository_inventory"), dict) else {}
    if inventory:
        for key in ("source_sha", "repo_head_sha"):
            if payload.get(key) and inventory.get(key) and payload[key] != inventory[key]:
                raise WebsiteAuthorityError("website_contract_conflict", "Conflicting repository source identities.")
            if inventory.get(key):
                payload.setdefault(key, inventory[key])
    contract = connection_contract(payload)
    if not contract:
        # B12: decided from the saved run and the connection's real state.
        from .website_connection_codes import missing_contract_error
        raise missing_contract_error(payload)
    domain = str(domain or payload.get("domain") or "").lower().strip()
    github_repo = str(github_repo or payload.get("github_repo") or "").strip()
    candidate = WebsiteConnection.objects.select_related("organization").filter(pk=contract["website_connection_id"]).first()
    if candidate is None:
        raise WebsiteAuthorityError("website_connection_not_found", "Website connection was not found.")
    if action in {"scan", "config_write", "preview", "setup", "publish", "merge", "custom_contract"}:
        from website_adapter import leave_alone
        leave_alone(candidate)
    from .website_failure_scope import failure_scope
    with failure_scope(candidate.organization_id):
        revision = payload.get("configuration_revision")
        if revision is not None and str(revision) != str(candidate.configuration_version):
            raise WebsiteAuthorityError("website_configuration_changed", "Refresh the reviewed website configuration.")
        cleanup = action in {"worker_cleanup", "restoration", "restoration_read", "cancel_operation", "cancel_receipt"}
        source_action = (guard_source_action(action, payload, follow_moved_preview=follow_moved_preview)
                         if not cleanup and single_source_resolver_enabled() else None)
        operation = None
        resume_check = {"draft_resume_id": draft_resume_id} if action == "read" and draft_resume_id else {}
        # Many commands (including reservations) begin with a generic read.
        # Only the worker's two explicit repository-read endpoints opt in.
        if (recovery_read is True and action == "read" and require_selected and payload.get("operation_id")
                and not (draft_resume_id or follow_moved_preview or nested_review_dispatch)
                and getattr(settings, "ARTICLES_RECOVERY_CHECK_ENABLED", False)):
            resume_check["recovery_read"] = True
        if cleanup:
            validate_operation(candidate, {**payload, "action": action}, worker_cleanup=action == "worker_cleanup",
                restoration=action in {"restoration", "restoration_read"}, cancellation=action == "cancel_operation", cancellation_receipt=action == "cancel_receipt")
            if domain.casefold() != candidate.organization.domain.casefold() or (github_repo and github_repo.casefold() != candidate.github_repo.casefold()):
                raise WebsiteAuthorityError("worker_cleanup_scope_mismatch", "Cleanup does not belong to this company and repository.")
        else:
            github_repo = followed_repository_name(source_action, payload, contract, candidate, github_repo)
            validate_authority(candidate, payload, action=action, domain=domain, github_repo=github_repo)
            operation = validate_operation(candidate, payload, **resume_check)
            require_repository_write_policy(action=action, domain=candidate.organization.domain)
        expected = str(payload.get("expected_source_sha") or payload.get("source_sha") or payload.get("repo_head_sha") or payload.get("last_scanned_sha") or "").lower()
        if expected and not SHA_PATTERN.fullmatch(expected):
            raise WebsiteAuthorityError("invalid_source_sha", "An exact source commit is required.", status=422)
        observed = observed_source_sha(candidate)
        if action in {"publish", "merge"} and observed and not expected:
            raise WebsiteAuthorityError("website_source_required", "Current source identity is required.")
        if action == "portable" and expected and observed and expected != observed:
            # A copy-ready run never touches the repository, so a newer commit
            # does not make its copy stale. Only with the follow switch off does
            # it still stop the run, as before.
            from .source_repin import follow_enabled as source_follow_enabled
            if not source_follow_enabled():
                raise WebsiteAuthorityError("website_source_changed", "The reviewed repository source changed.")
        snapshot = (candidate.generation, candidate.configuration_version, candidate.state, candidate.installation_id, candidate.authorized_by_id, observed)
        needs_head = not cleanup and action != "portable" and (bool(expected and observed and expected != observed) or action in {"publish", "merge"} or (action == "preview" and bool(expected)))
        targets = payload.get("publish_targets") if isinstance(payload.get("publish_targets"), list) else []
        static_proposals = [item for item in targets if action == "config_write" and isinstance(item, dict)
                            and item.get("delivery_adapter") == "static_dropin_v1" and (item.get("provisional") is True
                            or (isinstance(item.get("verification"), dict)
                                and item["verification"].get("status") == "awaiting_live_proof"))]
        from . import website_model_led_setup as model_led
        recipe_proposals = [item for item in targets if action == "config_write" and isinstance(item, dict)
                            and item.get("delivery_adapter") == model_led.ADAPTER]
        reviewed_proposals = static_proposals + recipe_proposals
        if len(reviewed_proposals) > 1:
            raise WebsiteAuthorityError("website_configuration_changed", "Recheck the selected static directory.")
        target_promotion = action == "config_write" and any(isinstance(item, dict) and (item.get("verification") or {}).get("status") in {"passed", "verified", "preview_verified"} for item in targets)
        needs_native = action in {"setup", "publish", "merge", "preview"} or target_promotion
        nested_review = website_nested_review.authorized_scope(candidate, action, operation, expected,
                                                              dispatch=nested_review_dispatch)
        # Partial checkpoints can retain an accepted publishing proof even when
        # they omit publish_targets. Recheck that proof's source outside the lock;
        # inventory without accepted proof does not promote publication readiness.
        retains_publication_proof = action == "config_write" and bool(expected) and candidate.targets.filter(
            generation=candidate.generation, source_sha=expected, verified_at__isnull=False,
            capabilities__publishingReady=True).exists()
        needs_head = needs_head or target_promotion or retains_publication_proof or require_current_head or bool(reviewed_proposals) or bool(nested_review and operation)
        # A reviewed child may pin an independently verified working branch.
        # This never replaces the selected default branch consent/observation.
        from .run_review_source import review_source_preflight, reviewed_source_scope
        reviewed_source = review_source_preflight(payload, candidate) if not cleanup else None
        if needs_native or needs_head:
            require_unlocked_remote_call()
        if nested_review:
            website_nested_review.verify_repository(candidate, read_repository_native_target(candidate))
        elif needs_native:
            verify_repository_native_target(candidate)
        followed = False
        if needs_head and reviewed_source is None:
            try:
                verify_repository_head(candidate, expected or candidate.verified_sha)
            except WebsiteAuthorityError as exc:
                if not proceed_past_moved_head(exc, action=action, source_action=source_action, payload=payload,
                        connection=candidate, pinned_sha=expected or candidate.verified_sha,
                        follow_moved_preview=follow_moved_preview):
                    raise
                # The run's pin is now stale: never record it as GitHub's head.
                followed = True
        setup_run, observed_recipe = None, None
        if reviewed_proposals:
            from .website_static_setup_review import validate_provisional_target
            if followed or reviewed_source is not None:
                raise WebsiteAuthorityError("website_source_changed", "The reviewed directory is not on the selected branch head.")
            proposal = reviewed_proposals[0]
            setup_run = validate_provisional_target(candidate, proposal, expected, payload,
                                                    tier=model_led.TIER if recipe_proposals else "static_dropin")
            if setup_run:
                observed_recipe = model_led.observe_deployment(candidate, proposal, expected)
                if observed_recipe:
                    verify_repository_head(candidate, expected)
        with transaction.atomic():
            # Fence concurrent consent edits without blocking foreign-key references from
            # run mirror writes. These locks guard mutable state, never primary keys.
            Organization.objects.select_for_update(no_key=True).get(pk=candidate.organization_id)
            connection = (
                WebsiteConnection.objects.select_for_update(of=("self",), no_key=True)
                .select_related("organization").get(pk=candidate.pk)
            )
            if reviewed_proposals:
                proposed_id = reviewed_proposals[0].get("target_id")
                selected_id = OrganizationContentConfig.objects.filter(website_connection=connection,
                    organization_id=connection.organization_id).values_list("default_publish_target_id", flat=True).first()
                selection = payload.get("default_publish_target_id") or selected_id
                if (selected_id and selection != selected_id
                        and connection.targets.filter(generation=connection.generation, target_key=selected_id,
                                                      verified_at__isnull=False).exists()):
                    raise WebsiteAuthorityError("website_target_changed", "The selected publishing target changed.")
                if static_proposals and connection.targets.filter(generation=connection.generation, target_key=proposed_id,
                                             verified_at__isnull=False).exists():
                    raise WebsiteAuthorityError("website_target_changed", "This target already has independent verification.")
            if action in {"setup", "publish", "merge", "config_write", "preview"}:
                require_run_not_stopped(payload, lock=True)
            current = (connection.generation, connection.configuration_version, connection.state, connection.installation_id, connection.authorized_by_id, observed_source_sha(connection))
            if current != snapshot:
                from .website_github_failure import taxonomy_active
                raise WebsiteAuthorityError("website_authority_raced" if taxonomy_active() else "website_connection_changed", "Website authority changed during verification. Refresh and retry.", retryable=True)
            if cleanup:
                validate_operation(connection, {**payload, "action": action}, worker_cleanup=action == "worker_cleanup",
                    restoration=action in {"restoration", "restoration_read"}, cancellation=action == "cancel_operation", cancellation_receipt=action == "cancel_receipt")
            else:
                validate_authority(connection, payload, action=action, domain=domain, github_repo=github_repo)
                # The expiry sweep changes the operation independently of the
                # website. Serialize its revocation with the token index write.
                if (resume_check.get("recovery_read") and operation is not None and operation.action == "article-recheck"
                        and not connection.operations.select_for_update().filter(
                            pk=operation.pk, action="article-recheck", state="ac_verifying").exists()):
                    raise WebsiteAuthorityError("website_operation_changed", "The website check ended.")
                locked_operation = validate_operation(connection, payload, **resume_check)
                if resume_check.get("recovery_read") and any(
                        op is not None and op.action == "article-recheck" for op in (operation, locked_operation)):
                    if (operation is None or locked_operation is None or operation.action != locked_operation.action
                            or operation.payload["binding"] != locked_operation.payload["binding"]):
                        raise WebsiteAuthorityError("website_operation_changed", "The website check changed.")
                    # Read lease only. The independent check must never write a head snapshot.
                    connection._article_recheck_binding = locked_operation.payload["binding"]
                if nested_review != website_nested_review.authorized_scope(connection, action, locked_operation, expected,
                                                                             dispatch=nested_review_dispatch):
                    raise WebsiteAuthorityError("website_connection_changed", "App-folder review authority changed during verification.")
                require_repository_write_policy(action=action, domain=connection.organization.domain)
            if setup_run:
                from workflow_runs.models import ContentFactoryRun
                locked_run = ContentFactoryRun.objects.select_for_update().filter(pk=setup_run.pk).first()
                if (locked_run is None or locked_run.result != setup_run.result or locked_run.run_request != setup_run.run_request
                        or locked_run.status != setup_run.status or locked_run.approval_state != setup_run.approval_state):
                    raise WebsiteAuthorityError("website_configuration_changed", "The approved recipe changed during verification.")
                if observed_recipe and selection == proposed_id:
                    connection._model_led_deployment_receipt = observed_recipe
            if require_selected and not OrganizationContentConfig.objects.filter(organization_id=connection.organization_id,
                    website_connection=connection, github_repo__iexact=connection.github_repo).exists():
                raise WebsiteAuthorityError("website_connection_changed", "This website is no longer selected.")
            target_key = contract.get("connection_target_id")
            if not target_key and action in {"publish", "merge"}:
                target_key = OrganizationContentConfig.objects.filter(website_connection=connection).values_list("default_publish_target_id", flat=True).first()
            target = connection.targets.filter(target_key=target_key, generation=connection.generation).first() if target_key else None
            if target_key and target is None:
                raise WebsiteAuthorityError("website_target_changed", "The publishing target changed.")
            if target and target.adapter != model_led.ADAPTER and (
                    action == "publish" or action == "merge" and "requiredProofVersion" in (target.capabilities or {})):
                from .website_sealed_workflow import required
                from .website_verification import current_ci_attestation
                from .website_live_verification import accepted as live_url_accepted
                if (required(connection, target) and not live_url_accepted(connection, target)
                        and current_ci_attestation(connection, target) is None):
                    raise WebsiteAuthorityError("ci_attestation_required", "The selected target needs its current execution proof.")
            if action in {"publish", "merge"} and target and (target.contract or {}).get("provisional"):
                from .website_setup_merge_proof import provisional_target_pending
                config = OrganizationContentConfig.objects.filter(website_connection=connection,
                    organization_id=connection.organization_id).first()
                if provisional_target_pending(config, target):
                    raise WebsiteAuthorityError("website_target_verification_required", "Verify the selected articles target.")
            if action in {"publish", "merge"} and target and target.adapter == "static_dropin_v1":
                from .website_content_files import has_static_deployment_proof
                if not has_static_deployment_proof(connection, target):
                    raise WebsiteAuthorityError("live_route_unavailable", "Verify the deployed articles directory and its article before publishing.")
            if action in {"publish", "merge"} and target and target.adapter == model_led.ADAPTER:
                if not model_led.verified_target(connection, target):
                    raise WebsiteAuthorityError("live_route_unavailable", "Verify the deployed articles recipe before publishing.")
            if action in {"publish", "merge"} and target and target.adapter == "custom_contract_v1":
                raise WebsiteAuthorityError("publishing_adapter_required", "A verified build contract needs an implemented article publishing adapter. Portable drafts remain available.")
            if action in {"publish", "merge"} and (target is None or not target.verified_at or not target.capabilities.get("publishingReady") or target.source_sha != connection.verified_sha):
                raise WebsiteAuthorityError("website_target_verification_required", "Select a verified publishing target.")
            from .website_live_status import enabled as ready_on_merge
            from .website_sealed_workflow import required as sealed_required
            if action in {"publish", "merge"} and not (ready_on_merge() and not sealed_required(connection, target)):
                # With ready-on-merge on, the verified target above is the proof;
                # the founder's host deploying it is only a status. A target
                # that needs sealed execution proof keeps its live check.
                from .activation import live_deployment_verified
                if not live_deployment_verified(connection, target):
                    raise WebsiteAuthorityError("deployment_verification_required", "Verify the current public articles integration before publishing.")
            heads_token = _verified_heads.set(_verified_heads.get() | {(str(connection.pk), connection.generation, expected)} if needs_head and not followed else _verified_heads.get())
            native_token = _verified_native_targets.set(_verified_native_targets.get() | {(str(connection.pk), connection.generation)} if needs_native and not nested_review else _verified_native_targets.get())
            nested_token = _nested_review_scope.set(nested_review)
            depth_token = _authority_depth.set(_authority_depth.get() + 1)
            try:
                with reviewed_source_scope(payload, connection, reviewed_source):
                    if (needs_head and not followed and reviewed_source is None and observed and expected != observed
                            and not getattr(connection, "_article_recheck_binding", None)):
                        check_source_identity(connection, payload)
                    yield connection
            finally:
                _authority_depth.reset(depth_token)
                _nested_review_scope.reset(nested_token)
                _verified_heads.reset(heads_token)
                _verified_native_targets.reset(native_token)


# One decision for "the founder's branch moved" (build plan workstream 4).
# Six guards used to answer it six ways (BE #1364, #1375, #1383; CF #1255,
# #1263, #1264). With ARTICLES_SINGLE_SOURCE_RESOLVER_ENABLED on, every caller
# asks resolve_run_source; off, each keeps its old path.

#: Run actions whose source decision is made here.
SOURCE_ACTIONS = ("read", "preview_retry", "repin", "terminal_callback", "publish")
#: What happened to the selected branch since the run's pinned commit.
SOURCE_STATES = ("unchanged", "fast_forward", "setup_files_changed", "repo_renamed",
                 "repo_unreachable", "history_rewritten", "unverified")
SOURCE_OUTCOMES = ("follow", "refuse", "unchanged")

# Each cell is (outcome, reason code). ``follow`` moves the run to the current
# head (or name), ``unchanged`` keeps its pin and lets it carry on, ``refuse``
# stops this action. A new action or state without a full row fails
# tests_single_source_resolver.
_FF = ("follow", "head_fast_forward")
_SETUP = ("refuse", "setup_files_changed")
_RENAMED = ("follow", "repository_renamed")
_UNREACHABLE = ("refuse", "repository_unreachable")
_REWRITTEN = ("refuse", "history_rewritten")
SOURCE_DECISIONS = {
    "read": {
        "unchanged": ("unchanged", "head_unchanged"), "fast_forward": _FF, "setup_files_changed": _SETUP,
        "repo_renamed": _RENAMED, "repo_unreachable": _UNREACHABLE, "history_rewritten": _REWRITTEN,
        # GitHub's compare could not be read: follow as the switch-on path did before.
        "unverified": ("follow", "head_moved_unverified"),
    },
    "preview_retry": {
        "unchanged": ("unchanged", "head_unchanged"), "fast_forward": _FF, "setup_files_changed": _SETUP,
        "repo_renamed": _RENAMED, "repo_unreachable": _UNREACHABLE, "history_rewritten": _REWRITTEN,
        "unverified": ("follow", "head_moved_unverified"),
    },
    "repin": {
        "unchanged": ("unchanged", "head_unchanged"), "fast_forward": _FF, "setup_files_changed": _SETUP,
        "repo_renamed": _RENAMED, "repo_unreachable": _UNREACHABLE, "history_rewritten": _REWRITTEN,
        # Re-pin re-reads GitHub's head itself (require_current_head).
        "unverified": ("follow", "head_moved_unverified"),
    },
    "terminal_callback": {
        # A callback reports work done on the pinned commit. It is recorded
        # whatever the branch did since; it never moves the pin itself.
        "unchanged": ("unchanged", "head_unchanged"),
        "fast_forward": ("unchanged", "callback_keeps_pin"),
        "setup_files_changed": ("unchanged", "callback_keeps_pin"),
        "repo_renamed": _RENAMED, "repo_unreachable": _UNREACHABLE,
        "history_rewritten": ("unchanged", "callback_keeps_pin"),
        "unverified": ("unchanged", "callback_keeps_pin"),
    },
    "publish": {
        # The founder approved the exact preview commit: publish never follows
        # a moved head (the preview is rebuilt first), only a rename.
        "unchanged": ("unchanged", "head_unchanged"),
        "fast_forward": ("refuse", "reviewed_source_moved"),
        "setup_files_changed": _SETUP,
        "repo_renamed": _RENAMED, "repo_unreachable": _UNREACHABLE, "history_rewritten": _REWRITTEN,
        "unverified": ("refuse", "reviewed_source_moved"),
    },
}


def single_source_resolver_enabled():
    """ARTICLES_SINGLE_SOURCE_RESOLVER_ENABLED, default off."""
    from django.conf import settings
    return bool(getattr(settings, "ARTICLES_SINGLE_SOURCE_RESOLVER_ENABLED", False))


@dataclass(frozen=True)
class SourceObservation:
    """What the selected branch did since the run's pin; ``state`` is one of SOURCE_STATES."""
    state: str
    pinned_sha: str = ""
    detail: tuple = ()


@dataclass(frozen=True)
class SourceDecision:
    """``outcome`` is follow, refuse or unchanged; ``reason`` is a stable code."""
    outcome: str
    reason: str
    action: str
    state: str

    @property
    def proceeds(self):
        return self.outcome != "refuse"


def decide_run_source(action, observation):
    """Pure table lookup; an unknown action or state refuses."""
    row = SOURCE_DECISIONS.get(action)
    if row is None:
        return SourceDecision("refuse", "unknown_source_action", action, getattr(observation, "state", ""))
    cell = row.get(observation.state)
    if cell is None:
        return SourceDecision("refuse", "unknown_source_state", action, observation.state)
    outcome, reason = cell
    from .source_repin import follow_enabled
    if outcome == "follow" and action in {"read", "preview_retry"} and observation.state != "repo_renamed" and not follow_enabled():
        # As before, reads and the owner's retry follow a push only with
        # ARTICLES_SOURCE_FOLLOW_ENABLED; re-pin keeps its own cohort checks.
        return SourceDecision("refuse", "source_follow_disabled", action, observation.state)
    return SourceDecision(outcome, reason, action, observation.state)


def classify_source_comparison(comparison, *, setup_cache=None, article_run=True):
    """Map one GitHub compare (pinned...head) to a SOURCE_STATES value, without network.

    Setup files are judged only for article runs: a setup run installs them.
    Changes to the article registry and content folder are not setup changes.
    """
    from .website_source_carry import decide, setup_paths
    if not isinstance(comparison, dict):
        return "unverified"
    status = comparison.get("status")
    if status == "identical":
        return "unchanged"
    if status != "ahead":
        return "history_rewritten" if status in {"diverged", "behind"} else "unverified"
    # The article list itself (registry_path) gains entries as articles land,
    # so only the files around it count.
    cache = {key: value for key, value in setup_cache.items() if key != "registry_path"} if isinstance(setup_cache, dict) else {}
    if not article_run or not setup_paths(cache):
        return "fast_forward"
    verdict = decide(cache, comparison, owned_merge=True)
    if verdict.get("reason") == "setup_files_changed":
        return "setup_files_changed"
    return "fast_forward" if verdict.get("carry") else "unverified"


def observe_run_source(run, connection, *, pinned_sha="", head_ref="", github_repo=""):
    """Read what the branch did since ``pinned_sha`` (one GitHub compare, outside locks)."""
    from .website_repository_identity import has_pausing_blocker
    claimed = str(github_repo or getattr(run, "github_repo", "") or "").strip()
    if claimed and claimed.casefold() != str(connection.github_repo or "").casefold():
        # The connection is matched by the permanent repository id, so a
        # different name here is a rename or transfer (D3).
        return SourceObservation("repo_unreachable" if has_pausing_blocker(connection) else "repo_renamed", pinned_sha)
    if has_pausing_blocker(connection):
        return SourceObservation("repo_unreachable", pinned_sha)
    if not pinned_sha:
        return SourceObservation("unverified", pinned_sha)
    if head_ref and head_ref == pinned_sha:
        return SourceObservation("unchanged", pinned_sha)
    from .source_repin import ARTICLE_WORKFLOWS
    from .website_source_carry import compare_sources, setup_paths
    config = OrganizationContentConfig.objects.filter(website_connection=connection).first()
    cache = getattr(config, "article_system_setup_cache", None)
    article_run = getattr(run, "workflow", "") in ARTICLE_WORKFLOWS
    comparison = compare_sources(connection, pinned_sha, head_ref or connection.branch,
        setup_files=setup_paths(cache) if article_run else None)
    return SourceObservation(classify_source_comparison(comparison, setup_cache=cache, article_run=article_run), pinned_sha)


def resolve_run_source(run, action, *, observation=None, connection=None, pinned_sha="", head_ref="", github_repo=""):
    """The one answer to "the founder's branch moved": follow, refuse or unchanged, with a reason.

    ``action`` is one of SOURCE_ACTIONS. Pass ``observation`` when the caller
    already knows the branch state; otherwise it is read from GitHub.
    """
    if observation is None:
        if connection is None:
            raise ValueError("resolve_run_source needs a connection or an observation.")
        pinned = pinned_sha or str((getattr(run, "run_request", None) or {}).get("expected_source_sha") or "")
        observation = observe_run_source(run, connection, pinned_sha=pinned, head_ref=head_ref, github_repo=github_repo)
    decision = decide_run_source(action, observation)
    logger.info("run_source_resolved run_id=%s action=%s state=%s outcome=%s reason=%s",
                getattr(run, "run_id", ""), action, observation.state, decision.outcome, decision.reason)
    return decision


def guard_source_action(action, payload, *, follow_moved_preview=False):
    """Which SOURCE_ACTIONS row an authority_guard call is, or None for the old path."""
    if follow_moved_preview and action in {"preview", "read"}:
        return "preview_retry"
    if action == "read":
        return "read"
    if action in {"publish", "merge"}:
        return "publish"
    if action == "config_write" and is_terminal_callback(payload):
        return "terminal_callback"
    return None


#: Worker events that end a run (also what record_denied_terminal_callback records).
TERMINAL_CALLBACK_EVENTS = frozenset({"generation_failed", "generation_blocked", "error", "article_system_setup_failed",
    "generation_pr_opened", "article_complete", "article_system_setup_complete", "article_system_setup_completed",
    "scan_complete", "scaffold_complete", "publish_bundle_ready", "content_ready", "article_system_setup_preview_failed"})


def is_terminal_callback(payload):
    """A terminal worker event, or an event-less terminal status snapshot."""
    payload = payload if isinstance(payload, dict) else {}
    event = str(payload.get("event_type") or payload.get("event") or "")
    return event in TERMINAL_CALLBACK_EVENTS or (not event and payload.get("status") in {"failed", "blocked", "completed"})


def proceed_past_moved_head(exc, *, action, source_action, payload, connection, pinned_sha, follow_moved_preview=False):
    """Whether authority_guard may carry on after GitHub's head no longer matches the pin.

    ``source_action`` is set only with ARTICLES_SINGLE_SOURCE_RESOLVER_ENABLED
    (see guard_source_action); then the resolver's table decides. Otherwise
    the old rule stays: only the owner's preview retry follows, and only with
    ARTICLES_SOURCE_FOLLOW_ENABLED.
    """
    if source_action is not None:
        if exc.authority_code != "website_source_changed":
            return False
        return resolve_run_source(_source_run(payload), source_action, connection=connection,
            pinned_sha=pinned_sha, github_repo=connection.github_repo).proceeds
    from .source_repin import follow_enabled as source_follow_enabled
    # "read" covers the retry's own attempt fence (advance_workflow_attempt).
    return bool(follow_moved_preview and action in {"preview", "read"} and exc.code == "website_source_changed"
                and source_follow_enabled())


def followed_repository_name(source_action, payload, contract, connection, github_repo):
    """The repository name authority_guard checks: the connection's, when the resolver follows a rename.

    Only the same permanent repository id qualifies, and only with the
    resolver switched on (``source_action`` set). Otherwise ``github_repo``
    is returned unchanged and validate_authority refuses a mismatch as before.
    """
    if (not source_action or not github_repo or github_repo.casefold() == str(connection.github_repo or "").casefold()
            or not contract.get("repository_id") or contract["repository_id"] != connection.repository_id):
        return github_repo
    decision = resolve_run_source(_source_run(payload), source_action, connection=connection, github_repo=github_repo)
    return connection.github_repo if decision.outcome == "follow" else github_repo


def _source_run(payload):
    from workflow_runs.models import ContentFactoryRun
    identifier = str(payload.get("run_id") or payload.get("job_id") or "")
    return ContentFactoryRun.objects.filter(run_id=identifier).first() if identifier else None



def scoped_run_contract(run):
    """Never retrofit old run consent from today's selected connection."""
    from .run_ownership import owner_receipt
    if owner_receipt(run) is not None:
        from .run_execution_control import current_execution_request
        saved = current_execution_request(run)
    else:
        saved = getattr(run, "run_request", None) or {}
    payload = _payload_with_context(saved)
    payload.setdefault("domain", getattr(run, "domain", ""))
    payload.setdefault("github_repo", getattr(run, "github_repo", ""))
    return payload


def run_action_authority(run, action):
    """Derive setup versus article publication from the persisted workflow."""
    if action == "merge-publish-pr":
        return "merge"
    if action in {"approve", "publish-pr", "promote-bundle"}:
        if run is not None and run.workflow in {"repo_scan", "article_system_setup", "scaffold_articles"}:
            return "setup"
        return "publish"
    return "setup"


RUN_CONTRACT_FILL_FIELDS = (*CONNECTION_FIELDS, "operation_id", "operation_attempt", "deletion_epoch")


def fill_callback_contract_from_run(payload, run_id):
    """Bind a worker callback that omitted its consent tuple to its own run's saved consent.

    La Vie run 73887ea8 (18 Nov 2026): a review-time callback for a bound run
    carried no connection fields, so authority_guard answered
    website_connection_required ("Reconnect this website") although the run's
    saved request named the live connection exactly, and the worker then
    blocked a run that was ready for review. Only the run's own saved request
    is read (never today's selected connection), only missing keys are added,
    and every authority check still runs on the result.
    """
    from django.conf import settings
    if not getattr(settings, "ARTICLES_CALLBACK_CONTRACT_FROM_RUN_ENABLED", True):
        return payload
    try:
        if connection_contract(_payload_with_context(payload)):
            return payload
    except WebsiteAuthorityError:
        return payload
    if not run_id:
        return payload
    from workflow_runs.models import ContentFactoryRun
    run = ContentFactoryRun.objects.filter(run_id=run_id).first()
    if run is None:
        return payload
    saved = scoped_run_contract(run)
    try:
        if not connection_contract(saved):
            return payload
    except WebsiteAuthorityError:
        return payload
    for key, expected in (("domain", run.domain), ("github_repo", run.github_repo)):
        claimed = str(payload.get(key) or "").strip()
        if claimed and expected and claimed.casefold() != str(expected).strip().casefold():
            return payload
    filled = dict(payload)
    for key in RUN_CONTRACT_FILL_FIELDS:
        if key not in filled and saved.get(key) not in (None, ""):
            filled[key] = saved[key]
    return filled


def guarded_service_write(action, *, only_repository=False, remote_actions=(), portable=False, cancellation_receipts=False, observation_fallback=False):
    """Fence legacy service handlers without weakening their existing permissions."""
    def decorate(method):
        @wraps(method)
        def wrapped(self, request, *args, **kwargs):
            data = request.query_params if request.method == "GET" else request.data
            payload = dict(data.items())
            if kwargs.get("run_id"):
                payload["run_id"] = kwargs["run_id"]
            if action == "config_write" and request.method != "GET":
                from workflow_runs.models import ContentFactoryRun
                from .run_reconciliation import authoritative_run
                from .run_ownership import WIRE_REQUEST_KEY, admitted_run_for_key
                saved_request = payload.get("run_request") if isinstance(payload.get("run_request"), dict) else {}
                wire = payload.get(WIRE_REQUEST_KEY, saved_request.get(WIRE_REQUEST_KEY))
                key = wire.get("dispatch_key") if isinstance(wire, dict) else payload.get("client_request_id", saved_request.get("client_request_id"))
                candidate = admitted_run_for_key(key)
                identifier = str(payload.get("run_id") or payload.get("job_id") or "")
                if candidate is None and identifier:
                    candidate = ContentFactoryRun.objects.filter(run_id=identifier).first()
                if authoritative_run(candidate):
                    # Callbacks/snapshots enter their typed observation adapter
                    # before this decorator. Any other old worker write remains
                    # held before method effects, claims, notifications or money.
                    return Response({"code": "owned_execution_requires_typed_observation", "retryable": False}, status=409)
            # A status-only cancellation receipt never requests repository
            # authority, including after reconnect or for an unbound draft.
            if (cancellation_receipts and request.method == "PUT" and payload.get("status") == "cancelled"
                    and not payload.get("event_type") and not payload.get("event")):
                from .service_views import _apply_cancellation_receipt
                return _apply_cancellation_receipt(str(kwargs.get("run_id") or payload.get("run_id") or ""), payload)
            if portable:
                from workflow_runs.models import ContentFactoryRun
                run_id = str(payload.get("run_id") or payload.get("job_id") or "")
                with transaction.atomic():
                    original = ContentFactoryRun.objects.select_for_update().filter(run_id=run_id).first() if run_id else None
                    if original is None and run_id:
                        from .dispatch_binding import bind_portable_dispatch_snapshot
                        original = bind_portable_dispatch_snapshot(remote_run_id=run_id, payload=payload)
                    if portable_run_update_allowed(original, payload, event_type=str(payload.get("event_type") or payload.get("event") or "")):
                        return method(self, request, *args, **kwargs)
            if only_repository and not needs_repository_authority(payload):
                return method(self, request, *args, **kwargs)
            if action == "config_write" and request.method != "GET":
                payload = fill_callback_contract_from_run(
                    payload, str(kwargs.get("run_id") or payload.get("run_id") or payload.get("job_id") or ""))
            cancellation_receipt_attempt = (cancellation_receipts and payload.get("status") == "cancelled"
                and not payload.get("event_type") and not payload.get("event"))
            try:
                if kwargs.get("action") in {"cancel", "deny"}:
                    return method(self, request, *args, **kwargs)
                effective_action = "setup" if kwargs.get("action") == "resume" else action
                if cancellation_receipt_attempt:
                    if REPOSITORY_CONFIG_FIELDS.intersection(payload):
                        raise WebsiteAuthorityError("cancellation_scope_mismatch", "Cancellation receipts cannot update website configuration.")
                    effective_action = "cancel_receipt"
                if action == "publish" and kwargs.get("run_id") and kwargs.get("action") in {"approve", "publish-pr", "promote-bundle"}:
                    from workflow_runs.models import ContentFactoryRun
                    original = ContentFactoryRun.objects.filter(run_id=kwargs["run_id"]).first()
                    effective_action = run_action_authority(original, kwargs["action"])
                with authority_guard(payload, action=effective_action) as connection:
                    from workflow_runs.models import ContentFactoryRun
                    run_id = str(kwargs.get("run_id") or payload.get("run_id") or payload.get("job_id") or "")
                    existing_run = ContentFactoryRun.objects.filter(run_id=run_id).first() if run_id else None
                    if existing_run:
                        if existing_run.organization_id != connection.organization_id:
                            raise WebsiteAuthorityError("website_scope_mismatch", "Run does not belong to this website company.")
                        saved_contract = connection_contract(existing_run.run_request or {})
                        if not saved_contract or any(saved_contract.get(key) != value for key, value in connection_contract(payload).items() if key in {"website_connection_id", "connection_generation", "repository_id"}):
                            raise WebsiteAuthorityError("website_run_changed", "This run was not dispatched for the current website connection.")
                    if action == "config_write" and existing_run and payload.get("review_update_operation_id"):
                        from .article_review_callbacks import processed_setup_review_replay
                        if processed_setup_review_replay(payload, child_id=run_id):
                            return Response({"status": "duplicate", "job_id": run_id,
                                "event_id": payload["event_id"]}, status=200)
                    if action == "config_write" and effective_action != "cancel_receipt":
                        if REPOSITORY_CONFIG_FIELDS.intersection(payload):
                            source_payload = {**payload, **(payload.get("repository_inventory") if isinstance(payload.get("repository_inventory"), dict) else {})}
                            check_source_identity(connection, source_payload, required=True)
                        validate_template_update(payload)
                    if kwargs.get("action") not in remote_actions:
                        response = method(self, request, *args, **kwargs)
                    else:
                        response = None
                    if action == "config_write" and effective_action != "cancel_receipt" and response is not None and response.status_code < 300:
                        record_scan_evidence(connection, payload)
                        from .website_prepare import wake_prepare_after_commit
                        wake_prepare_after_commit(connection.pk)
                        if run_id:
                            run = ContentFactoryRun.objects.filter(run_id=run_id).first()
                            from .run_reconciliation import authoritative_run
                            if run and not authoritative_run(run):
                                updated_request = {**(run.run_request or {}), **connection_contract(payload),
                                    **{key: payload[key] for key in ("operation_id", "operation_attempt", "deletion_epoch") if key in payload}}
                                if updated_request != run.run_request:
                                    run.run_request = updated_request
                                    run.save(update_fields=["run_request", "updated_at"])
                    if response is not None:
                        if response.status_code < 300 and existing_run and request.method != "GET" and (existing_run.run_request or {}).get("operation_id"):
                            from .website_operations import observe_workflow_status
                            existing_run.refresh_from_db()
                            observe_workflow_status(existing_run, payload)
                        return response
                # These actions synchronously call the worker, which calls our
                # authority/token/config APIs back. Release every row lock first.
                with owner_operation_scope(payload):
                    return method(self, request, *args, **kwargs)
            except WebsiteAuthorityError as exc:
                # Cancellation is a control receipt, including while the
                # revoking transaction is still uncommitted. Missing operation
                # proof cannot be converted into an accepted progress snapshot.
                if observation_fallback and not cancellation_receipt_attempt and exc.code not in {
                    "run_cancelled", "website_operation_cancelled", "website_data_deleted", "website_connection_deleted",
                }:
                    from .run_observations import observation_payload, proven_run
                    run_id = str(kwargs.get("run_id") or payload.get("run_id") or "")
                    original = proven_run(run_id, payload)
                    if original is not None:
                        from .service_views import _apply_run_snapshot
                        safe = observation_payload(payload, original)
                        refusals = list((safe.get("result") or {}).get("authority_refusals") or [])
                        refusals.append({"at": timezone.now().isoformat(), "code": exc.code,
                            **({"raise_site": exc.raise_site} if getattr(exc, "raise_site", None) else {})})
                        safe["result"] = {**(safe.get("result") or {}), "authority_refusals": refusals[-100:]}
                        response = _apply_run_snapshot(run_id, safe)
                        if response.status_code < 300:
                            response.status_code = 200
                            response.data.update(sync_status="observation_only", authority_denied={"code": exc.code, "message": str(exc)})
                        return response
                recorded = record_denied_terminal_callback(payload, exc)
                return Response({**exc.as_dict(), "terminal_failure_recorded": recorded}, status=exc.status)
        return wrapped
    return decorate


def queue_website_followup(kind, *, data, arguments):
    """Persist a callback follow-up without worker HTTP inside the callback lock."""
    if kind not in {"publish_article", "trigger_article_generation", "confirm_topic"}:
        raise ValueError("Unsupported website follow-up")
    binding = {**connection_contract(data), "domain": str(data.get("domain") or "")}
    with authority_guard(binding, action="config_write") as website:
        arguments = sanitized_evidence(arguments)
        if kind == "trigger_article_generation":
            article = dict(arguments.get("article_request") or {})
            original = connection_contract(article)
            if original and any(binding.get(key) != value for key, value in original.items()):
                raise WebsiteAuthorityError("website_connection_changed", "Pending article belongs to a previous website connection.")
            arguments["article_request"] = {**article, **binding, "github_repo": website.github_repo,
                "client_request_id": article.get("client_request_id") or f"callback:{data.get('job_id')}:{kind}"}
        elif kind == "confirm_topic":
            arguments["source_run_id"] = str(data.get("job_id") or "")
        digest = evidence_digest({"kind": kind, "job_id": data.get("job_id"), "dedupe_key": data.get("dedupe_key"), "arguments": arguments})
        operation, _ = WebsiteConnectionOperation.objects.get_or_create(
            idempotency_key=f"{website.pk}:followup:{digest}", defaults={
                "connection": website, "generation": website.generation, "action": "worker_followup",
                "payload": {"kind": kind, "arguments": arguments, "binding": binding, "source_run_id": str(data.get("job_id") or ""), "callback_dedupe_key": str(data.get("dedupe_key") or "")},
                "receipt": {"status": "queued", "repository_modified": False},
            })
        return operation




def needs_repository_authority(data):
    """Research-only callbacks remain independent of website publishing consent.

    B12: decided from the saved run's workflow and binding, not from the
    callback's event name. Connection or repository-config fields in the
    payload, a repository workflow claimed by the payload, or a repository
    without a workflow always require the guard. Event-name prefixes are read
    only for a callback whose run is not saved here.
    """
    if any(key in data for key in CONNECTION_FIELDS) or REPOSITORY_CONFIG_FIELDS.intersection(data) or (data.get("github_repo") and not data.get("workflow")):
        return True
    if str(data.get("workflow") or "") in REPOSITORY_WORKFLOWS:
        return True
    run_id = data.get("run_id") or data.get("job_id")
    if run_id:
        from workflow_runs.models import ContentFactoryRun
        run = ContentFactoryRun.objects.filter(run_id=run_id).only("run_id", "workflow", "run_request", "domain", "github_repo").first()
        if run is not None:
            if run.workflow in REPOSITORY_WORKFLOWS:
                return True
            try:
                return bool(connection_contract(_payload_with_context(getattr(run, "run_request", None) or {})))
            except WebsiteAuthorityError:
                return True
    event = str(data.get("event_type") or data.get("event") or "")
    return event.startswith(("scan_", "scaffold_", "article_system_setup_", "generation_", "preview_", "publish_", "article_"))


def archive_repository_templates(config, connection=None):
    """Keep templates under their original repository identity before invalidation."""
    connection = connection or config.website_connection
    if connection:
        for purpose in ("article_template", "design_guide", "resource_prompt"):
            body = getattr(config, purpose) or ""
            if body:
                verdict = template_validation(body)
                WebsiteTemplateRevision.objects.get_or_create(connection=connection, purpose=purpose,
                    digest=hashlib.sha256(body.encode()).hexdigest(), defaults={"generation": connection.generation,
                    "body": body, "provenance": "legacy_saved", "status": "validated" if verdict["valid"] else "quarantined", "validation": verdict})


def invalidate_repository_config(config, *, archive_templates=True):
    """Clear only repository-derived projections; retain company/editorial facts."""
    if archive_templates:
        archive_repository_templates(config)
    fields = []
    for name in REPOSITORY_CONFIG_FIELDS:
        try:
            field = config._meta.get_field(name)
        except Exception:
            continue
        value = "" if name in {"article_path_pattern", "registry_path"} else field.get_default()
        setattr(config, name, value)
        fields.append(name)
    config.save(update_fields=[*fields, "updated_at"])
    # Source may remain in immutable snapshots, but mutable library projections
    # must not cross a repository or generation boundary.
    from .models import GeneratedComponent, ComponentMapping, WebsiteDesignSnapshot
    GeneratedComponent.objects.filter(organization=config.organization).delete()
    ComponentMapping.objects.filter(organization=config.organization).delete()
    WebsiteDesignSnapshot.objects.filter(organization=config.organization, is_active=True).update(is_active=False, status="superseded")


def _read_repository_by_id(installation_id, repo, repository_id, *, organization=None):
    """GitHub's current metadata for a repository found by its permanent id.

    For a P2 organisation this keeps ``read_bound_repository``'s rules: the
    provider boundary must be unlocked, and a 401 from a stale cached token
    is retried once with a freshly minted one.
    """
    from django.conf import settings
    from integrations import http_client
    from integrations.services.github_app import create_installation_access_token
    from .p2_foundation import p2_applies
    refresh_enabled = (organization is not None
                       and getattr(settings, "ARTICLES_CONNECTION_REFUSAL_CODES_ENABLED", False)
                       and p2_applies(organization))
    if refresh_enabled:
        require_unlocked_remote_call()
    arguments = dict(installation_id=installation_id, repository=repo,
                     repository_id=repository_id, permission_mode="read")

    def send(credential):
        return http_client.get(f"https://api.github.com/repositories/{repository_id}", headers={
            "Authorization": f"Bearer {credential.token}", "Accept": "application/vnd.github+json"}, timeout=(3, 15))
    response = send(create_installation_access_token(**arguments))
    if response.status_code == 401 and refresh_enabled:
        response = send(create_installation_access_token(**arguments, use_cache=False))
    return response


def verify_repository_access(*, user, repo, organization=None, repository_id=None):
    """Verify exact selected-repo access and immutable identity before binding.

    With ``repository_id`` (an already linked repository) the repository is
    read by that permanent id, and GitHub's current ``full_name`` is returned
    even when ``repo`` is an older name: a rename or transfer is the same
    repository. Without it, the name GitHub returns must match ``repo``.
    """
    from integrations import http_client
    from integrations.services.github_installations import installation_for_repo, installation_for_repository_id
    from integrations.services.github_app import create_installation_access_token
    if type(repository_id) is not int or repository_id < 1:
        repository_id = None
    # A moved repository is no longer in the installation its old owner name
    # points at, so a linked repository is looked up by id first.
    inst = installation_for_repository_id(user, repository_id) if repository_id is not None else None
    if inst is None:
        inst = installation_for_repo(user, repo)
    if inst is None:
        raise WebsiteAuthorityError("github_authorization_required", "Authorize the GitHub App for this repository first.")
    try:
        if repository_id is not None:
            response = _read_repository_by_id(str(inst.installation_id), repo, repository_id,
                                              organization=organization)
        elif organization is not None:
            from types import SimpleNamespace
            from integrations.services.github_connections import read_bound_repository
            response = read_bound_repository(SimpleNamespace(installation_id=inst.installation_id,
                github_repo=repo, repository_id=None, organization=organization), f"https://api.github.com/repos/{repo}")
        else:
            credential = create_installation_access_token(installation_id=inst.installation_id, repository=repo, permission_mode="read")
            response = http_client.get(f"https://api.github.com/repos/{repo}", headers={"Authorization": f"Bearer {credential.token}", "Accept": "application/vnd.github+json"}, timeout=(3, 15))
        response.raise_for_status()
        metadata = response.json()
        from .website_github_failure import taxonomy_active
        if taxonomy_active() and (not isinstance(metadata, dict) or type(metadata.get("id")) is not int or metadata["id"] < 1 or not isinstance(metadata.get("full_name"), str) or not isinstance(metadata.get("default_branch"), str) or not metadata["default_branch"]):
            raise ValueError("Invalid GitHub repository payload")
        if not isinstance(metadata.get("id"), int) or metadata["id"] < 1:
            raise ValueError("Repository identity mismatch")
        if repository_id is not None:
            if metadata["id"] != repository_id or not isinstance(metadata.get("full_name"), str):
                raise ValueError("Repository identity mismatch")
        elif metadata["full_name"].casefold() != repo.casefold():
            from .website_github_failure import taxonomy_active
            if taxonomy_active():
                raise WebsiteAuthorityError("github_repository_identity_mismatch", "GitHub returned a different repository identity.")
            raise ValueError("Repository identity mismatch")
    except WebsiteAuthorityError:
        raise
    except Exception as exc:
        from .website_github_failure import github_failure
        raise github_failure(exc, legacy_code="github_repository_unavailable", legacy_message="GitHub could not verify access to this selected repository. Reconnect GitHub and retry.") from exc
    return {"repository_id": metadata["id"], "github_repo": metadata["full_name"], "installation_id": str(inst.installation_id), "branch": str(metadata.get("default_branch") or "")}


def bind_website(config, *, user, repo, app_root="", branch="", site_url="", reconnect=False, expected=None,
                 repository_id=None):
    """Explicitly authorize a selected website; stale work cannot call this path.

    ``repository_id`` names an already linked repository by its permanent id,
    so a stored name that GitHub has since renamed or moved still verifies.
    """
    prepared = prepare_website_binding(config, user=user, repo=repo, app_root=app_root, branch=branch,
                                       site_url=site_url, repository_id=repository_id)
    return bind_verified_website(config, prepared, user=user, reconnect=reconnect, expected=expected)


@dataclass(frozen=True)
class PreparedWebsiteBinding:
    """Server-verified GitHub metadata and the validated destination."""

    metadata: dict
    app_root: str
    branch: str
    site_url: str
    source_sha: str = ""


def valid_branch(branch) -> str:
    """The name of a branch as Git allows it. Empty means the repository's default branch."""
    branch = str(branch or "").strip()
    if branch and (len(branch) > 255 or branch.startswith(("-", "/")) or branch.endswith(("/", ".", ".lock")) or any(piece in branch for piece in ("..", "@{", "\\", " ", "~", "^", ":", "?", "*", "[")) or any(ord(char) < 32 for char in branch)):
        raise WebsiteAuthorityError("invalid_repository_branch", "Use a valid branch name for the selected repository.", status=400)
    return branch


def prepare_website_binding(config, *, user, repo, app_root="", branch="", site_url="", repository_id=None):
    """Validate the target and read GitHub evidence before taking write locks."""
    repo = str(repo or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo) or repo.split("/")[-1] in {".", ".."}:
        raise WebsiteAuthorityError("invalid_github_repository", "Choose a GitHub owner/repository.", status=400)
    from .founder_journey_cohort import is_new_journey
    new_journey = is_new_journey(config.organization)
    if new_journey and str(app_root or "").strip() in ROOT_FOLDER_SPELLINGS:
        # D-09: "the whole repository" spelled as a folder never blocks a
        # new-journey founder's publishing.
        app_root = ""
    app_root = safe_repository_path(app_root, allow_empty=True)
    if len(app_root) > 500:
        raise WebsiteAuthorityError("invalid_repository_path", "Application root is too long.", status=400)
    branch = valid_branch(branch)
    from .website_failure_scope import failure_scope
    from django.conf import settings
    from .p2_foundation import p2_applies
    by_id = {"repository_id": repository_id} if repository_id else {}
    with failure_scope(config.organization_id):
        if (getattr(settings, "ARTICLES_CONNECTION_REFUSAL_CODES_ENABLED", False)
                and p2_applies(config.organization)):
            metadata = verify_repository_access(user=user, repo=repo, organization=config.organization, **by_id)
        else:
            metadata = verify_repository_access(user=user, repo=repo, **by_id)
    prior = config.website_connection
    selecting = prior is None or prior.repository_id != metadata["repository_id"]
    if selecting:
        # Plan E8: a grant without contents access fails here, at selection,
        # with the missing permission named, not later inside a paid setup.
        from .website_repository_selection import permission_check
        permission_check(metadata["installation_id"])
    if new_journey and branch and branch.removeprefix("refs/heads/") == metadata["branch"]:
        # D-09: naming the repository's default branch is the same as leaving it empty.
        branch = ""
    return PreparedWebsiteBinding(metadata=metadata, app_root=app_root, branch=branch, site_url=site_url)


def bind_verified_website(config, prepared, *, user, reconnect=False, expected=None, check_merge_ability=True):
    """Persist the result of prepare_website_binding without calling GitHub."""
    import website_adapter
    from website_adapter import connecting
    from .repo_health_operations import queue as queue_build_probe
    metadata = prepared.metadata
    repo = metadata["github_repo"]
    app_root, branch, site_url = prepared.app_root, prepared.branch, prepared.site_url
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=config.organization_id)
        config.refresh_from_db()
        current = config.website_connection
        if current:
            from .website_lifecycle import guard_removal
            guard_removal(current)
        if reconnect and current and not connection_contract(expected or {}):
            raise WebsiteAuthorityError("website_connection_required", "Review the current connection before reconnecting.")
        if expected and current:
            contract = connection_contract(expected)
            if contract and (contract["website_connection_id"] != str(current.pk) or contract["connection_generation"] != current.generation):
                raise WebsiteAuthorityError("website_connection_changed", "The connection changed during authorization. Refresh and retry.")
        if website_adapter.on_new_path(current):
            # There the repository alone says which website it is, and the rest of this function is not for it.
            if current.repository_id == metadata["repository_id"]:
                _refresh_same_repository(config, current, metadata, user=user, reconnect=True)
                connecting.linked_again(current, user, branch=branch or metadata["branch"])
                return current
            connecting.make_room(current)
        as_new = current is None or current.state == "disconnected"
        same = bool(current and current.repository_id == metadata["repository_id"] and current.app_root == app_root
                    and current.branch == (branch or metadata["branch"]) and current.site_url == (site_url or config.organization.domain))
        if same and current.state == "connected":
            # The same repository (by permanent id) and target: this only
            # refreshes GitHub's current name and authorization. Running it as
            # a lifecycle transition cancelled in-flight runs and held goals
            # and cleared publish targets, auto-publish and discovery. "Reset
            # saved setup" starts over.
            _refresh_same_repository(config, current, metadata, user=user, reconnect=reconnect)
            queue_build_probe(current)
            return current
        if same and current.state != "connected" and not reconnect:
            # Choosing the same repository again is the explicit reconnect.
            reconnect = True
        if same and current.state == "paused" and _same_owner(current, metadata, user):
            # B20: resume keeps generation, proof, targets and runs. Pushes were
            # tracked while paused, so the verified source is still current.
            resumed = _resume_paused(config, current, metadata, user=user)
            queue_build_probe(resumed)
            return resumed
        restorable = revoked_proof(current, metadata, user) if same else None
        kept_config = ({name: getattr(config, name) for name in REPOSITORY_CONFIG_FIELDS if hasattr(config, name)}
            if restorable else None)
        if current:
            archive_repository_templates(config, current)
        elif any(getattr(config, key) for key in ("article_template", "design_guide", "resource_prompt")):
            legacy = WebsiteConnection.objects.create(organization=config.organization, github_repo=config.github_repo or repo,
                site_url=config.organization.domain, state="disconnected", blockers=[{"code": "legacy_archived", "message": "Historical templates require fresh repository verification."}])
            archive_repository_templates(config, legacy)
        if current:
            placements = []
            if not same and getattr(getattr(current, "_state", None), "adding", None) is False:
                from .website_reset import placements_before_switch
                placements = placements_before_switch(current)
            previous = transition_connection(config, action="reconnect" if same else "disconnect",
                expected=contract_for(current), idempotency_key=f"bind:{uuid.uuid4()}", verified_reconnect=same)
            if placements:
                previous.payload = {**previous.payload, "retained_placements": placements}
                previous.save(update_fields=["payload"])
            current.refresh_from_db()
        if same:
            connection = current
            connection.installation_id = metadata["installation_id"]
            connection.authorized_by = user
            connection.github_repo = metadata["github_repo"]
            connection.save(update_fields=["installation_id", "authorized_by", "github_repo", "updated_at"])
        else:
            connection = WebsiteConnection.objects.create(organization=config.organization, authorized_by=user, app_root=app_root,
                site_url=site_url or config.organization.domain, **{**metadata, "branch": branch or metadata["branch"]})
            # What MLAI added to this code before can still be taken out of it.
            from website_adapter.ending import follow
            follow(connection)
        target_blocker = None
        if connection.app_root:
            target_blocker = {"code": "APPLICATION_ROOT_VERIFICATION_REQUIRED", "message": "Inventory is available. Native website changes need an adapter verified for this application root."}
        elif connection.branch != metadata["branch"]:
            target_blocker = {"code": "SETUP_BRANCH_VERIFICATION_REQUIRED", "message": "Inventory is available. Native website changes need an adapter verified for this selected branch."}
        if target_blocker:
            connection.blockers = [*connection.blockers, target_blocker]
            connection.save(update_fields=["blockers", "updated_at"])
        config.website_connection = connection
        invalidate_repository_config(config, archive_templates=False)
        config.github_repo = metadata["github_repo"]
        config.github_installation_id = metadata["installation_id"]
        config.save(update_fields=["website_connection", "github_repo", "github_installation_id", "updated_at"])
        if (as_new or not same) and connecting.begin(connection, user):
            return connection
        queue_build_probe(connection)
    if restorable:
        # D17: the same repository, installation and owner reconnected after a
        # revoke. Proof comes back only after a fresh head read; runs never do.
        _restore_after_reconnect(config, connection, restorable, kept_config)
    if not same and check_merge_ability:
        # Plan E8: can the founder merge alone? Advice for the journey's ask
        # only; every merge still re-reads the live policy (never raises).
        from .website_repository_selection import record_merge_ability
        record_merge_ability(connection, user=user)
    return connection


def _restore_after_reconnect(config, connection, restorable, kept_config):
    """Put back the revoked proof and its repository settings, or keep the fresh scan (never raises)."""
    try:
        if kept_config:
            config.refresh_from_db()
            fields = [name for name in kept_config if name not in {"publish_targets", "default_publish_target_id"}]
            for name in fields:
                setattr(config, name, kept_config[name])
            restored = restore_revoked_proof(config, connection, restorable)
            if restored and fields:
                OrganizationContentConfig.objects.filter(pk=config.pk).update(
                    **{name: kept_config[name] for name in fields}, updated_at=timezone.now())
            config.refresh_from_db()
            connection.refresh_from_db()
    except Exception:
        logger.exception("website_reconnect_proof_restore_failed connection=%s", connection.pk)


def _refresh_same_repository(config, connection, metadata, *, user, reconnect):
    """Store GitHub's current name and installation for the already connected repository.

    Generation, setup, publish targets and running work are kept. Access was
    just verified, so a "give MLAI access" blocker is cleared.
    """
    from .website_repository_identity import ACCESS_BLOCKER
    fields = []
    if connection.github_repo != metadata["github_repo"]:
        connection.github_repo = metadata["github_repo"]
        fields.append("github_repo")
    if reconnect or connection.installation_id != metadata["installation_id"]:
        connection.installation_id = metadata["installation_id"]
        connection.authorized_by = user
        fields += ["installation_id", "authorized_by"]
    blockers = [item for item in connection.blockers or [] if not (isinstance(item, dict) and item.get("code") == ACCESS_BLOCKER)]
    if blockers != (connection.blockers or []):
        connection.blockers = blockers
        fields.append("blockers")
    if fields:
        connection.save(update_fields=[*fields, "updated_at"])
    if config.github_repo != metadata["github_repo"] or config.github_installation_id != metadata["installation_id"]:
        config.github_repo = metadata["github_repo"]
        config.github_installation_id = metadata["installation_id"]
        config.save(update_fields=["github_repo", "github_installation_id", "updated_at"])


def transition_connection(config, *, action, expected, idempotency_key="", verified_reconnect=False):
    """Commit revocation before async cancellation, retaining customer content."""
    if action not in {"pause", "disconnect", "reconnect", "reset", "cleanup", "revoke", "purge"}:
        raise WebsiteAuthorityError("invalid_connection_action", "Unknown website action.", status=400)
    if action == "reconnect" and not verified_reconnect:
        raise WebsiteAuthorityError("github_verification_required", "Verify GitHub access before reconnecting.")
    contract = connection_contract(expected)
    if len(idempotency_key) > 200:
        raise WebsiteAuthorityError("invalid_operation_key", "Operation key is too long.", status=400)
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=config.organization_id)
        config.refresh_from_db()
        if not config.website_connection_id:
            from .website_connection_codes import not_connected
            raise not_connected("Connect this website before changing its lifecycle.")
        if not contract:
            raise WebsiteAuthorityError("website_connection_required", "Reload the web app or update MLAI, then change this website's lifecycle.")
        connection = WebsiteConnection.objects.select_for_update().get(pk=config.website_connection_id)
        key = f"{connection.pk}:{idempotency_key or uuid.uuid4()}"
        existing = WebsiteConnectionOperation.objects.filter(idempotency_key=key).first()
        if existing:
            if existing.action != action:
                raise WebsiteAuthorityError("operation_key_conflict", "This operation key was used for another action.")
            return existing
        if expected.get("configuration_revision") is not None and str(expected["configuration_revision"]) != str(connection.configuration_version):
            raise WebsiteAuthorityError("website_configuration_changed", "Refresh the reviewed website configuration.")
        if str(connection.pk) != contract["website_connection_id"] or connection.generation != contract["connection_generation"]:
            raise WebsiteAuthorityError("website_connection_changed", "The website connection changed. Refresh and retry.")
        if action not in {"revoke", "disconnect"}:
            from .website_lifecycle import guard_removal
            guard_removal(connection)
        if action == "pause":
            # B20: pausing holds repository writes (validate_authority refuses
            # every write action while paused) and nothing else. Generation,
            # verified source, targets, settings and in-flight runs are kept,
            # so resume continues where pause stopped.
            return _pause_connection(config, connection, key=key)
        if action == "cleanup":
            # A cleanup request proposes a patch; it is never authority to push
            # after disconnection or to delete untracked customer files.
            return WebsiteConnectionOperation.objects.create(connection=connection, generation=connection.generation,
                idempotency_key=key, action=action, state="pending", payload={"mutation_ids": [str(x) for x in connection.repository_mutations.values_list("id", flat=True)],
                    "setup_run_ids": list(connection.repository_mutations.exclude(run_id="").values_list("run_id", flat=True)), "attempt": 1},
                receipt={"status": "proposal_requested", "requires_review": True, "repository_modified": False})
        old_generation = connection.generation
        restorable = _restorable_proof(config, connection) if action == "revoke" else None
        from .website_first_article_billing import cancel_held_goals
        cancel_held_goals(connection)
        retiring = connection.operations.filter(generation=old_generation)
        if action in {"disconnect", "revoke"}:
            retiring = retiring.exclude(action="remove-articles")
        retiring.exclude(
            # Settlement belongs to the original paid goal and must survive
            # revocation, including a refund queued by cancel_held_goals above.
            action__in=["disconnect", "revoke", "purge", "cancel-operation", "usage-refresh", "goal-refund"]
        ).exclude(action="prepare", receipt__has_key="first_article_billing"
        ).exclude(state__in=["completed", "failed", "blocked", "cancelled", "deleted", "denied"]).update(
            state="cancelled", receipt={"status": "authority_revoked", "repository_modified": False}, updated_at=timezone.now())
        connection.generation += 1
        connection.configuration_version += 1
        connection.state = {"pause": "paused", "disconnect": "disconnected", "revoke": "revoked", "reconnect": "connected", "reset": connection.state, "purge": "disconnected"}[action]
        connection.disconnected_at = timezone.now() if action in {"disconnect", "revoke", "purge"} else None
        connection.capabilities = {**(connection.capabilities or {}), "publishingReady": False, "previewSupported": False} if action == "pause" else {}
        connection.verified_sha = ""
        connection.last_verified_at = None
        from .website_operations import deletion_epoch
        watermark = deletion_epoch(connection)
        connection.blockers = [{"code": "scan_required", "message": "Scan the current repository to verify its capabilities.", "retryable": False}] if action in {"reset", "reconnect"} else []
        if action in {"disconnect", "revoke", "purge"}:
            config.github_token_encrypted = ""
            config.github_refresh_token_encrypted = ""
            config.save(update_fields=["github_token_encrypted", "github_refresh_token_encrypted", "updated_at"])
        if action == "purge":
            watermark = max(watermark + 1, connection.configuration_version)
        if watermark:
            connection.blockers.append({"code": "website_data_deleted", "deletion_epoch": watermark, "message": "Previous website data was removed."})
        connection.save()
        saved = getattr(getattr(connection, "_state", None), "adding", None) is False
        if action in {"disconnect", "purge"} and saved:
            # A website on the new path keeps its list of changes and nothing else.
            from website_adapter.ending import let_go
            let_go(connection)
        if action in {"disconnect", "revoke"} and saved:
            from .website_removal import stop_for_revocation
            stop_for_revocation(connection)
        from .website_readiness import shadow as readiness_shadow
        readiness_shadow(connection, "access_change", detail={"action": action})
        config.publish_targets = []
        config.default_publish_target_id = None
        config.auto_publish = False
        config.daily_discovery_enabled = False
        config.article_system = {**(config.article_system or {}), "publish_disconnected_at": timezone.now().isoformat()}
        config.save(update_fields=["publish_targets", "default_publish_target_id", "auto_publish", "daily_discovery_enabled", "article_system", "updated_at"])
        from .article_recovery_agents import purge as clear_recovery
        from .article_recovery_metrics import purge as clear_metrics
        clear_recovery(connection.pk)
        clear_metrics(connection.pk)
        if action in {"reset", "reconnect", "purge"}:
            invalidate_repository_config(config)
        if action == "purge":
            connection.operations.filter(action__in=["goal-usage", "usage-refresh", "goal-alert", "article-recheck"]).delete()
            connection.scan_snapshots.all().delete()
            connection.template_revisions.all().delete()
            connection.targets.all().delete()
            config.github_token_encrypted = ""
            config.github_refresh_token_encrypted = ""
            config.github_installation_id = ""
            config.save(update_fields=["github_token_encrypted", "github_refresh_token_encrypted", "github_installation_id", "updated_at"])
        if action in {"disconnect", "revoke", "purge"}:
            from .models import ResearchAutomation
            ResearchAutomation.objects.filter(organization=connection.organization, status="active").update(status="paused", updated_at=timezone.now())
        from workflow_runs.models import ContentFactoryRun
        scoped_runs = ContentFactoryRun.objects.filter(organization=connection.organization, workflow__in=REPOSITORY_WORKFLOWS).filter(
            Q(run_request__website_connection_id=str(connection.pk))
            | Q(result__run_owner_execution_v1__current_scope__website_connection_id=str(connection.pk))
            | Q(github_repo__iexact=connection.github_repo, run_request__website_connection_id__isnull=True))
        from .run_reconciliation import authoritative_run
        from .run_execution_control import current_execution_request
        scoped_run_rows = []
        for run in scoped_runs:
            if authoritative_run(run):
                try:
                    current = current_execution_request(run)
                except (ValueError, TypeError, KeyError):
                    # Revocation must still commit; an unreadable command
                    # identity remains held for explicit reconciliation.
                    current = None
                if current is not None and (current.get("website_connection_id") != str(connection.pk)
                        or current.get("connection_generation") != old_generation):
                    continue
            scoped_run_rows.append(run)
        from .run_status_contract import TERMINAL
        active_runs = [run for run in scoped_run_rows if run.status not in TERMINAL]
        runs = [run.run_id for run in active_runs]
        # A terminal run can still own a hosted preview. Stop its runtime without
        # changing completed article history or claiming that a PR was undone.
        stop_preview_runs = [run.run_id for run in scoped_run_rows]
        pending_auto_merge_prs = []
        for saved in ContentFactoryRun.objects.filter(organization=connection.organization, github_repo__iexact=connection.github_repo).values_list("result", flat=True):
            if not isinstance(saved, dict):
                continue
            if saved.get("publish_auto_merge_state") or saved.get("auto_merge") or saved.get("auto_merge_enabled"):
                nested = saved.get("article_system_setup") if isinstance(saved.get("article_system_setup"), dict) else {}
                url = saved.get("pr_url") or nested.get("pr_url")
                if url:
                    pending_auto_merge_prs.append(str(url))
        # Keep the records and remote outcome evidence; this is a durable consent
        # cancellation, not a claim that an already-issued remote write vanished.
        from .website_cancellation_retirement import bindings_for
        cancel_bindings = bindings_for(scoped_run_rows)
        for run in active_runs:
            if authoritative_run(run):
                continue
            # B24: a transition, not the founder, stopped this run; record who
            # and why so its follow-up restarts it or tells the founder once.
            run.status, run.error, run.resume_available = "cancelled", "Website connection changed.", False
            run.result = {**(run.result if isinstance(run.result, dict) else {}), "cancellation_reason": "system_stop",
                "cancelled_by": "system", "cancellation_transition": action, "cancellation_generation": old_generation}
            run.save(update_fields=["status", "error", "resume_available", "result", "updated_at"])
        return WebsiteConnectionOperation.objects.create(connection=connection, generation=connection.generation, idempotency_key=key,
            action=action, state="pending", payload={"cancel_run_ids": runs, "stop_preview_run_ids": stop_preview_runs, "previous_generation": old_generation, "disable_auto_merge_prs": sorted(set(pending_auto_merge_prs)), "attempt": 1, "deletion_epoch": watermark,
                "cancel_run_bindings": cancel_bindings,
                "preserve_published_articles": True,
                **({"restorable_proof": restorable} if restorable else {})},
            receipt={"authority_revoked": action != "reconnect", "repository_modified": False,
                "retained": ["published_articles", "website_files", "company_details", "editorial_policy", "history"],
                "artifact_retention": {"status": "retained", "erasure_performed": False,
                    "categories": ["worker_run_artifacts", "worker_checkpoints", "generated_media", "repository_copies"]},
                "remote_cleanup_pending": True})



def _pause_connection(config, connection, *, key):
    """Hold writes without wiping proof, targets, settings or runs (B20); inside the lifecycle lock."""
    if connection.state == "paused":
        existing = connection.operations.filter(action="pause", generation=connection.generation).order_by("-created_at").first()
        if existing is not None:
            return existing
    connection.state = "paused"
    connection.save(update_fields=["state", "updated_at"])
    return WebsiteConnectionOperation.objects.create(connection=connection, generation=connection.generation,
        idempotency_key=key, action="pause", state="completed", payload={"attempt": 1, "kept": PAUSE_KEEPS},
        receipt={"status": "paused", "authority_revoked": False, "repository_modified": False, "retained": list(PAUSE_KEEPS)})


# What a pause keeps; only repository writes wait for resume.
PAUSE_KEEPS = ("generation", "verified_source", "publish_targets", "settings", "runs")


def _restorable_proof(config, connection):
    """The proof a revoke may hand back to a reconnect of the very same repository (D17).

    Only a build-proof target (one whose Ready rests on MLAI's own build, not
    the founder's sealed CI) is restorable: its proof needs no operation of
    the old generation. Returns None when nothing may be restored.
    """
    from .website_contract import SHA_PATTERN
    key = str(config.default_publish_target_id or "")
    target = connection.targets.filter(generation=connection.generation, target_key=key).first() if key else None
    if (target is None or not target.verified_at or not SHA_PATTERN.fullmatch(connection.verified_sha or "")
            or target.source_sha != connection.verified_sha or not (connection.capabilities or {}).get("publishingReady")):
        return None
    from .website_source_carry import carriable
    if not carriable(connection, target):
        return None
    return {"generation": connection.generation, "target_key": key, "verified_sha": connection.verified_sha,
        "repository_id": connection.repository_id, "installation_id": str(connection.installation_id or ""),
        "authorized_by_id": connection.authorized_by_id, "branch": connection.branch, "app_root": connection.app_root,
        "capabilities": dict(connection.capabilities or {}),
        "last_verified_at": connection.last_verified_at.isoformat() if connection.last_verified_at else None,
        "publish_targets": list(config.publish_targets or [])}


def _resume_paused(config, connection, metadata, *, user):
    """Resume a paused website in place: same repository, installation and owner (B20)."""
    connection.state = "connected"
    connection.disconnected_at = None
    connection.github_repo = metadata["github_repo"]
    connection.save(update_fields=["state", "disconnected_at", "github_repo", "updated_at"])
    WebsiteConnectionOperation.objects.create(connection=connection, generation=connection.generation,
        idempotency_key=f"{connection.pk}:resume:{uuid.uuid4()}", action="reconnect", state="completed",
        payload={"attempt": 1, "resumed_from": "paused"},
        receipt={"status": "resumed", "authority_revoked": False, "repository_modified": False, "retained": list(PAUSE_KEEPS)})
    if config.github_repo != metadata["github_repo"]:
        config.github_repo = metadata["github_repo"]
        config.save(update_fields=["github_repo", "updated_at"])
    return connection


def _same_owner(connection, metadata, user):
    """Same installation and same consenting owner as the saved connection."""
    owner = getattr(user, "pk", None)
    return (owner is not None and str(connection.installation_id or "") == str(metadata.get("installation_id") or "")
        and connection.authorized_by_id == owner)


def revoked_proof(connection, metadata, user):
    """The proof the latest revoke of this connection kept, if this reconnect may restore it (D17).

    Same repository id, installation and owner as at revoke time, on the
    generation the revoke created. Anything else starts from a fresh scan.
    """
    if connection.state != "revoked":
        return None
    revoke = connection.operations.filter(action="revoke").order_by("-created_at").first()
    saved = (revoke.payload or {}).get("restorable_proof") if revoke else None
    if (not isinstance(saved, dict) or revoke.generation != connection.generation
            or saved.get("repository_id") != metadata.get("repository_id")
            or saved.get("repository_id") != connection.repository_id
            or saved.get("installation_id") != str(metadata.get("installation_id") or "")
            or saved.get("authorized_by_id") is None or saved.get("authorized_by_id") != getattr(user, "pk", None)
            or saved.get("branch") != connection.branch or saved.get("app_root") != connection.app_root):
        return None
    return saved


def restore_revoked_proof(config, connection, saved):
    """After a reconnect, restore the revoked proof only once GitHub's head is read again (D17).

    The head is read fresh. At the saved verified commit the proof is restored
    as it was; past it, only when one GitHub compare shows the articles setup
    files untouched (the same carry rule a push uses). Runs are never revived:
    the revoke cancelled them and only their "start again" notice remains.
    Returns the restored source, or "" when the reconnect keeps its fresh scan.
    """
    from datetime import datetime
    from .website_source_sync import read_head
    from . import website_source_carry as carry
    try:
        require_unlocked_remote_call()
    except RuntimeError:
        return ""
    head = read_head(connection)
    if not head:
        return ""
    old_sha = saved["verified_sha"]
    decision = {"carry": True, "from_sha": old_sha}
    if head != old_sha:
        cache = getattr(config, "article_system_setup_cache", None)
        comparison = carry.compare_sources(connection, old_sha, head)
        decision = {**carry.decide(cache, comparison, owned_merge=False), "from_sha": old_sha} if comparison else {"carry": False}
        if not decision.get("carry"):
            return ""
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=config.organization_id)
        website = WebsiteConnection.objects.select_for_update().get(pk=connection.pk)
        old = website.targets.filter(generation=saved["generation"], target_key=saved["target_key"]).first()
        if (website.state != "connected" or website.generation <= saved["generation"] or old is None
                or old.source_sha != old_sha or website.verified_sha
                or website.targets.filter(generation=website.generation).exists()):
            return ""
        target = WebsiteConnectionTarget.objects.create(connection=website, target_key=old.target_key,
            generation=website.generation, version=old.version, adapter=old.adapter, adapter_version=old.adapter_version,
            source_sha=old.source_sha, contract=dict(old.contract or {}),
            capabilities={**(old.capabilities or {}), "restoredFromGeneration": saved["generation"]}, verified_at=old.verified_at)
        if not carry.carriable(website, target):
            target.delete()
            return ""
        website.verified_sha = old_sha
        if head != old_sha and not carry.apply_carry(website, target.target_key, head, decision):
            target.delete()
            return ""
        website.capabilities = {**(website.capabilities or {}), **{key: value for key, value in saved["capabilities"].items()
            if key in CAPABILITY_KEYS}}
        website.blockers = [item for item in website.blockers or [] if not (isinstance(item, dict)
            and item.get("code") in {"scan_required", "repository_source_changed"})]
        stamp = saved.get("last_verified_at")
        website.last_verified_at = datetime.fromisoformat(stamp) if stamp else old.verified_at
        website.save(update_fields=["verified_sha", "capabilities", "blockers", "last_verified_at", "updated_at"])
        WebsiteScanSnapshot.objects.get_or_create(connection=website, generation=website.generation,
            run_id=f"github-head:{head}", fingerprint=evidence_digest({"source_sha": head}),
            defaults={"source_sha": head, "detector_version": "github_head", "evidence": {"source": "reconnect_head_read",
                "branch": website.branch}})
        current = OrganizationContentConfig.objects.select_for_update().get(pk=config.pk)
        current.default_publish_target_id = saved["target_key"]
        current.publish_targets = saved.get("publish_targets") or []
        current.save(update_fields=["default_publish_target_id", "publish_targets", "updated_at"])
        WebsiteConnectionOperation.objects.create(connection=website, generation=website.generation,
            idempotency_key=f"{website.pk}:restore-proof:{website.generation}", action="reconnect", state="completed",
            payload={"attempt": 1, "restored_from_generation": saved["generation"], "head_sha": head, "carried_from": old_sha if head != old_sha else ""},
            receipt={"status": "proof_restored", "authority_revoked": False, "repository_modified": False, "runs_revived": False})
    logger.info("website_reconnect_proof_restored connection=%s generation=%s head=%s", connection.pk, website.generation, head)
    return head


def offboard_website_connections(organization, *, user=None, purge=False):
    """Revoke departing-owner authority and purge backend website evidence.

    Only minimal provider/cancellation references survive until the durable
    revocation outbox completes. Worker artifacts follow their separate retention
    policy. A shared company's other owner's grant remains.
    """
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=organization.pk)
        config = OrganizationContentConfig.objects.filter(organization=organization).first()
        websites = WebsiteConnection.objects.select_for_update().filter(organization=organization)
        if not purge:
            websites = websites.filter(authorized_by=user)
        for website in list(websites):
            from .website_first_article_billing import cancel_held_goals
            cancel_held_goals(website)
            if config and config.website_connection_id == website.pk:
                transition_connection(config, action="revoke", expected=contract_for(website))
                website.refresh_from_db()
            elif website.state not in {"revoked", "disconnected"}:
                previous_generation = website.generation
                website.generation += 1
                website.state = "revoked"
                website.capabilities = {}
                website.verified_sha = ""
                website.save(update_fields=["generation", "state", "capabilities", "verified_sha", "updated_at"])
                WebsiteConnectionOperation.objects.create(connection=website, generation=website.generation,
                    idempotency_key=f"{website.pk}:offboard:{uuid.uuid4()}", action="revoke",
                    payload={"previous_generation": previous_generation, "cancel_run_ids": [], "disable_auto_merge_prs": []})
            from .article_recovery_agents import purge as clear_recovery
            from .article_recovery_metrics import purge as clear_metrics
            clear_recovery(website.pk)
            clear_metrics(website.pk)
            if not purge:
                continue
            from website_adapter.ending import let_go
            let_go(website)
            from .website_operations import deletion_epoch
            watermark = max(deletion_epoch(website) + 1, website.configuration_version)
            website.blockers = [item for item in website.blockers if isinstance(item, dict) and item.get("code") != "website_data_deleted"] + [
                {"code": "website_data_deleted", "deletion_epoch": watermark, "message": "Previous website data was removed."}]
            website.save(update_fields=["blockers", "updated_at"])
            website.operations.filter(action__in=["goal-usage", "usage-refresh", "goal-alert", "live-status", "article-recheck"]).delete()
            website.scan_snapshots.all().delete()
            website.template_revisions.all().delete()
            website.targets.all().delete()
            website.repository_mutations.all().delete()
            # Cleanup approval ceases when the owning company is deleted.
            from .website_first_article_refunds import retain_financial_refunds_for_erasure
            financial_pending=retain_financial_refunds_for_erasure(website)
            pending = list(website.operations.filter(state="pending"))
            for operation in pending:
                if operation.action=="goal-refund":
                    continue
                operation.payload = {key: operation.payload[key] for key in
                    ("previous_generation", "cancel_run_ids", "stop_preview_run_ids", "disable_auto_merge_prs", "cancel_run_bindings") if key in operation.payload}
                operation.payload["purge_after_reconciliation"] = True
                operation.receipt = {"authority_revoked": True, "website_database_evidence_erased": True,
                    "database_erasure_scope": ["scan_snapshots", "template_revisions", "publication_targets", "mutation_receipts"],
                    "artifact_retention": {"status": "retained", "erasure_performed": False,
                        "categories": ["worker_run_artifacts", "worker_checkpoints", "generated_media", "repository_copies"]},
                    "repository_modified": False, "remote_cleanup_pending": True}
                operation.save(update_fields=["payload", "receipt", "updated_at"])
            if pending or financial_pending:
                website.authorized_by = None
                website.site_url = ""
                website.app_root = ""
                website.blockers = [item for item in website.blockers if item.get("code") == "website_data_deleted"]
                website.save(update_fields=["authorized_by", "site_url", "app_root", "blockers", "updated_at"])
            else:
                website.delete()


def record_scan_evidence(connection, data):
    """Promote validated snapshots only while the caller holds the consent lock."""
    if not _authority_depth.get():
        # Public callers follow the same two-phase path as service callbacks.
        with authority_guard({**contract_for(connection), **data}, action="config_write") as current:
            outcome = record_scan_evidence(current, data)
        connection.refresh_from_db()
        return outcome
    data = sanitized_evidence(data)
    inventory = data.get("repository_inventory") if isinstance(data.get("repository_inventory"), dict) else {}
    sha = str(data.get("source_sha") or data.get("repo_head_sha") or data.get("commit_sha") or data.get("last_scanned_sha") or inventory.get("source_sha") or inventory.get("repo_head_sha") or "")
    from .website_contract import SHA_PATTERN
    if sha and not SHA_PATTERN.fullmatch(sha):
        raise WebsiteAuthorityError("invalid_source_sha", "Repository evidence requires an exact source commit.", status=422)
    if sha:
        evidence = {key: data[key] for key in ("repository_inventory", "tech_stack", "repo_execution_contract", "article_system", "publish_targets", "scan_summary", "capability_snapshot") if key in data}
        fingerprint = evidence_digest(evidence)
        WebsiteScanSnapshot.objects.get_or_create(connection=connection, generation=connection.generation,
            run_id=str(data.get("run_id") or data.get("job_id") or f"config:{fingerprint}"), fingerprint=fingerprint,
            defaults={"source_sha": sha, "detector_version": str(data.get("detector_version") or "legacy"), "evidence": evidence})
        caps = dict(connection.capabilities or {})
        if connection.verified_sha and connection.verified_sha != sha:
            caps.update(publishingReady=False, previewSupported=False)
        if inventory.get("discovery_complete") is True or any(key in data for key in ("tech_stack", "article_system")):
            caps["inventoryReady"] = True
            # Reset/reconnect asks for a scan; this scan of the current
            # generation answers it, so the prompt must not outlive it. On a
            # website never verified, a source-changed lock left by an older
            # push guards nothing either.
            # Same conservative test as the push handler
            # (website_reconciliation._never_verified).
            never_verified = (not connection.verified_sha and not caps.get("publishingReady")
                and not connection.targets.filter(generation=connection.generation, verified_at__isnull=False).exists())
            stale = {"scan_required", "repository_source_changed"} if never_verified else {"scan_required"}
            connection.blockers = [item for item in connection.blockers if item.get("code") not in stale]
        # Direct publishing needs an adapter's verification evidence at this SHA;
        # a detected file/legacy scaffold cache alone is not verification.
        targets = data.get("publish_targets") if isinstance(data.get("publish_targets"), list) else []
        from .website_content_files import has_static_deployment_proof
        from . import website_model_led_setup as model_led
        from types import SimpleNamespace
        deployment = getattr(connection, "_model_led_deployment_receipt", None)
        if deployment and deployment["source_sha"] == sha and OrganizationContentConfig.objects.filter(
                website_connection=connection, organization_id=connection.organization_id,
                default_publish_target_id=deployment["target_id"]).exists():
            model_led.record_deployment(connection, deployment)
        verified = False
        preview = False
        native_allowed = True
        if any(isinstance(target, dict) and (target.get("verification") or {}).get("status") in {"passed", "verified", "preview_verified"} for target in targets):
            try:
                if (str(connection.pk), connection.generation) not in _verified_native_targets.get():
                    if transaction.get_connection().in_atomic_block:
                        raise WebsiteAuthorityError("website_target_recheck_required", "Verify the native target outside the write transaction.", retryable=True)
                    verify_repository_native_target(connection)
            except WebsiteAuthorityError as exc:
                if exc.code not in {"APPLICATION_ROOT_VERIFICATION_REQUIRED", "SETUP_BRANCH_VERIFICATION_REQUIRED"}:
                    raise
                native_allowed = False
                connection.blockers = [item for item in connection.blockers if item.get("code") != exc.code] + [{"code": exc.code, "message": str(exc)}]
        for target in targets:
            if not isinstance(target, dict) or not target.get("target_id"):
                continue
            proof = target.get("verification") if isinstance(target.get("verification"), dict) else {}
            ready = native_allowed and proof.get("status") in {"passed", "verified"} and proof.get("source_sha") == sha
            preview_ready = native_allowed and proof.get("status") == "preview_verified" and proof.get("base_sha") == sha and bool(SHA_PATTERN.fullmatch(str(proof.get("source_sha") or "")))
            previous = connection.targets.filter(target_key=str(target["target_id"]), generation=connection.generation).first()
            recipe_adapter = target.get("delivery_adapter") == model_led.ADAPTER
            if recipe_adapter:
                from .website_model_led_publication import MERGE as PUBLICATION
                preview_ready = False
                row = SimpleNamespace(contract=target, target_key=target["target_id"], source_sha=sha)
                ready = model_led.verified_target(connection, row)
                if ready:
                    target = model_led.certified_contract(connection, target, sha)
                    proof = target["verification"]
                elif PUBLICATION in proof:
                    # Keep the accepted prior row so the same pending publication
                    # remains eligible for an authenticated repeat observation.
                    continue
            from .incident_guards import target_update_allowed, proof_stamp
            from .website_publishing_inputs import candidate_for_target, has_candidate, PublishingInputsError
            if not (recipe_adapter and ready) and not target_update_allowed(previous, target, generation=connection.generation, sha=sha):
                from .website_sealed_workflow import required
                from .website_verification import current_ci_attestation
                from .website_live_verification import accepted as live_url_accepted
                accepted_proof = (not required(connection, previous) or live_url_accepted(connection, previous)
                    or current_ci_attestation(connection, previous) is not None)
                if previous.adapter == "static_dropin_v1" and not has_static_deployment_proof(connection, previous):
                    continue
                if previous.adapter == model_led.ADAPTER:
                    accepted_proof = model_led.verified_target(connection, previous)
                verified |= bool(native_allowed and accepted_proof and previous.source_sha == sha and previous.capabilities.get("publishingReady"))
                preview |= bool(native_allowed and accepted_proof and previous.source_sha == sha and (previous.contract.get("verification") or {}).get("preview_capable"))
                continue
            try:
                candidate = candidate_for_target(target)
            except PublishingInputsError:
                raise WebsiteAuthorityError("ci_attestation_contract_mismatch", "The publishing input candidate is incomplete or inconsistent.") from None
            if candidate is not None:
                # Worker flags and copied legacy proof cannot attest the new
                # execution inputs. Store this proposal without certification.
                ready = preview_ready = False
            # A static build can become eligible for deployment verification. Only
            # the second pass below can promote the website after that separate proof.
            if target.get("delivery_adapter") != "static_dropin_v1":
                verified |= bool(ready and target.get("publish_capability") in {"direct", "hook"})
                preview |= bool((ready or preview_ready) and proof.get("preview_capable"))
            custom_certified = bool(previous and previous.adapter == "custom_contract_v1" and previous.capabilities.get("adapterCertified")
                and previous.contract.get("contract_digest") == target.get("contract_digest"))
            WebsiteConnectionTarget.objects.update_or_create(connection=connection, target_key=str(target["target_id"]), generation=connection.generation, defaults={
                "adapter": str(target.get("delivery_adapter") or ""),
                "adapter_version": str(target.get("adapter_version") or ""), "source_sha": sha, "contract": target,
                "capabilities": {"publishingReady": bool(ready), "adapterCertified": custom_certified,
                    "previewSupported": bool(native_allowed and previous and previous.source_sha == sha
                        and previous.capabilities.get("previewSupported"))},
                "verified_at": (previous.verified_at if previous and previous.source_sha == sha and evidence_digest(previous.contract) == evidence_digest(target) else proof_stamp(proof) or timezone.now()) if ready or preview_ready else None})
        # Absence from a scan is not revocation of an accepted proof.
        accepted_targets = connection.targets.filter(generation=connection.generation, source_sha=sha, verified_at__isnull=False)
        from .website_publishing_inputs import has_candidate
        for accepted in accepted_targets:
            if accepted.adapter == "static_dropin_v1" and not has_static_deployment_proof(connection, accepted):
                continue
            from .website_sealed_workflow import required
            from .website_verification import current_ci_attestation
            from .website_live_verification import accepted as live_url_accepted
            if accepted.adapter == model_led.ADAPTER:
                if not model_led.verified_target(connection, accepted):
                    continue
            elif (required(connection, accepted) and not live_url_accepted(connection, accepted)
                    and current_ci_attestation(connection, accepted) is None):
                continue
            verified |= bool(native_allowed and accepted.capabilities.get("publishingReady"))
            preview |= bool(native_allowed and ((accepted.contract.get("verification") or {}).get("preview_capable")
                or accepted.capabilities.get("previewSupported")
                or (sha == connection.verified_sha and caps.get("previewSupported")
                    and accepted.capabilities.get("publishingReady"))))
        if verified or preview:
            check_source_identity(connection, {"source_sha": sha}, required=True)
            if (str(connection.pk), connection.generation, sha) not in _verified_heads.get():
                if transaction.get_connection().in_atomic_block:
                    raise WebsiteAuthorityError("website_source_recheck_required", "Verify source outside the write transaction.", retryable=True)
                verify_repository_head(connection, sha)
            connection.blockers = [item for item in connection.blockers if item.get("code") != "repository_source_changed"]
        if "publish_targets" in data:
            caps["publishingReady"] = verified and connection.state == "connected"
            caps["previewSupported"] = preview
        connection.capabilities = caps
        if verified:
            connection.verified_sha = sha
            stamps = [row.verified_at for row in connection.targets.filter(generation=connection.generation, source_sha=sha, verified_at__isnull=False)]
            connection.last_verified_at = max(stamps) if stamps else connection.last_verified_at
        elif preview:
            # Preview proof binds the base without certifying publication.
            connection.verified_sha = sha
            if connection.last_verified_at is None:
                connection.last_verified_at = timezone.now()
    for purpose in ("article_template", "design_guide", "resource_prompt"):
        body = data.get(purpose)
        if body is None:
            continue
        validation = template_validation(body)
        digest = hashlib.sha256(str(body).encode()).hexdigest()
        WebsiteTemplateRevision.objects.get_or_create(connection=connection, purpose=purpose, digest=digest, defaults={
            "generation": connection.generation, "source_sha": sha, "provenance": str(data.get("template_provenance") or "worker_generated"),
            "status": "validated" if validation["valid"] else "quarantined", "body": body, "validation": validation})
    config = OrganizationContentConfig.objects.get(website_connection=connection)
    caps = dict(connection.capabilities or {})
    caps["templatesValid"] = all(template_validation(getattr(config, field))["valid"] for field in ("article_template", "design_guide"))
    caps["generationReady"] = bool(caps.get("publishingReady"))
    connection.capabilities = caps
    connection.save(update_fields=["capabilities", "verified_sha", "last_verified_at", "blockers", "updated_at"])
    from .website_readiness import shadow as readiness_shadow
    readiness_shadow(connection, "verification_recorded", source_sha=sha, detail={"source": "scan_evidence"})


def validate_template_update(data):
    """Bad optional generation cannot replace a previously valid template."""
    for purpose in ("article_template", "design_guide", "resource_prompt"):
        if purpose not in data:
            continue
        verdict = template_validation(data[purpose])
        if not verdict["valid"]:
            raise WebsiteAuthorityError("TEMPLATE_VALIDATION_FAILED", f"{purpose}: {verdict['message']}", status=422,
                field_errors=[{"artifact": purpose, "path": purpose, "code": verdict["code"], "message": verdict["message"]}])


def dispatch_contract(domain, payload, *, action="read", source_run_id=""):
    """Bind a new dispatch, or preserve immutable consent from its source run."""
    from workflow_runs.models import ContentFactoryRun
    if source_run_id:
        run = ContentFactoryRun.objects.filter(run_id=source_run_id).first()
        if run is None:
            from .models import ContentFactoryJob
            job = ContentFactoryJob.objects.filter(job_id=source_run_id).first()
            if job is None:
                raise WebsiteAuthorityError("website_source_run_required", "This repository operation requires its original run.")
            binding = {**(job.request_meta or {}), "domain": job.domain}
        else:
            binding = scoped_run_contract(run)
        if not domain:
            domain = binding.get("domain") or ""
    else:
        config = OrganizationContentConfig.objects.select_related("website_connection__organization").filter(organization__domain=domain).first()
        if not config or not config.website_connection:
            from .website_connection_codes import not_connected
            raise not_connected("Connect the selected website before repository work.")
        supplied = connection_contract(payload)
        binding = dict(payload) if supplied else contract_for(config.website_connection)
    binding = {**binding, "domain": domain, "github_repo": payload.get("github_repo") or binding.get("github_repo")}
    with authority_guard(binding, action=action) as website:
        result = connection_contract(binding)
        expected_sha = binding.get("expected_source_sha") or (website.verified_sha if not source_run_id else "")
        if expected_sha:
            result["expected_source_sha"] = expected_sha
        return result



# An approved setup's PR stays mergeable after a refused attempt marked it blocked.
SETUP_PR_OPEN_STATUSES = frozenset({"setup_pr_created", "pr_created", "checks_failed", "manual_merge_required",
    "setup_changes_failed"})


def _hosted_build_proven(gates, preview, head_sha):
    """The hosted platform build rendered this exact commit.

    Static sites are verified on the hosted platform deployment and skip the
    local build by design (``local_build_status: skipped``). Their exact render
    of the PR head is the build proof; an environment- or baseline-blocked local
    build is not.
    """
    proof = preview.get("proof") if isinstance(preview.get("proof"), dict) else {}
    return bool(gates.get("local_build_skipped") is True and gates.get("local_build_status") == "skipped"
        and gates.get("local_build_environment_blocked") is not True
        and gates.get("local_build_baseline_blocked") is not True
        and (preview.get("previewMode") or preview.get("preview_mode")) == "platform_deployment"
        and preview.get("exactRender") is True and preview.get("commitSha") == head_sha
        and proof.get("commitSha") == head_sha)


def _source_observed(website, source_sha):
    """This generation recorded the exact branch head, from a GitHub push or a scan.

    A connection last verified before the customer's own later commits keeps an
    older verified_sha until its next full verification. A setup built on the
    newer observed head is still exact; the merge rechecks the live head.
    """
    return bool(isinstance(website, WebsiteConnection) and source_sha and WebsiteScanSnapshot.objects.filter(
        connection_id=website.pk, generation=website.generation, source_sha=source_sha).exists())


def setup_pr_open(run):
    """An approved setup whose pull request is recorded open and not yet merged."""
    result = run.result if isinstance(run.result, dict) else {}
    setup = result.get("article_system_setup") if isinstance(result.get("article_system_setup"), dict) else {}
    return bool(run.workflow == "article_system_setup" and run.status == "completed"
        and run.approval_state == "approved"
        and result.get("status") in SETUP_PR_OPEN_STATUSES and setup.get("status") in SETUP_PR_OPEN_STATUSES
        and "merged" not in {result.get("merge_status"), setup.get("merge_status")}
        and (result.get("pr_url") or setup.get("pr_url") or result.get("pr_number") or setup.get("pr_number")))


def setup_kit_check_failed(run):
    """MLAI's own verification job failed on this setup pull request (not the site's CI)."""
    from .website_setup_merge_policy import VERIFICATION_KIT_CHECKS
    result = run.result if isinstance(run.result, dict) else {}
    setup = result.get("article_system_setup") if isinstance(result.get("article_system_setup"), dict) else {}
    return all(item.get("merge_status") == "checks_failed" and item.get("checks_source") == VERIFICATION_KIT_CHECKS
        for item in (result, setup))


def _current_run_scope_filter(connection):
    """Query projection for current scope; effect guards still verify the ticket."""
    from django.db.models import Q
    current = Q(result__run_owner_execution_v1__current_scope__website_connection_id=str(connection.pk),
                result__run_owner_execution_v1__current_scope__connection_generation=connection.generation)
    initial = (Q(result__run_owner_execution_v1__current_scope__isnull=True)
        & Q(run_request__website_connection_id=str(connection.pk), run_request__connection_generation=connection.generation))
    return current | initial


def open_setup_pr_run(connection, *, source_sha):
    """The current generation's newest open setup pull request, if built on source_sha.

    Its exact proof is checked again when the owner publishes. An open pull
    request built on an older branch head is stale; a new setup replaces it.
    """
    from workflow_runs.models import ContentFactoryRun
    if not source_sha:
        return None
    rows = ContentFactoryRun.objects.filter(_current_run_scope_filter(connection),
        organization_id=connection.organization_id, workflow="article_system_setup",
        status="completed", approval_state="approved").order_by("-updated_at")[:10]
    run = next((row for row in rows if setup_pr_open(row)
        and str(row.github_repo or "").casefold() == str(connection.github_repo or "").casefold()), None)
    if run is None or str(scoped_run_contract(run).get("expected_source_sha") or "") != source_sha:
        return None
    return run


def setup_settled_at(run, source_sha):
    """This setup already delivered source_sha: its own merge, or an adopted kit with no PR."""
    result = run.result if isinstance(run.result, dict) else {}
    setup = result.get("article_system_setup") if isinstance(result.get("article_system_setup"), dict) else {}
    response = result.get("merge_response") if isinstance(result.get("merge_response"), dict) else {}
    if not source_sha or run.workflow != "article_system_setup" or run.status != "completed":
        return False
    if "merged" in {result.get("merge_status"), setup.get("merge_status")}:
        return source_sha in {result.get("merge_sha"), response.get("sha")}
    return bool(result.get("adopted") is True and not (result.get("pr_number") or result.get("pr_url")
        or setup.get("pr_number") or setup.get("pr_url"))
        and str(scoped_run_contract(run).get("expected_source_sha") or "") == source_sha)


def setup_installed_kit(run):
    """The setup carried the verification kit, so its branch's own CI can prove it."""
    result = run.result if isinstance(run.result, dict) else {}
    setup = result.get("article_system_setup") if isinstance(result.get("article_system_setup"), dict) else {}
    adoption = result.get("adoption") if isinstance(result.get("adoption"), dict) else setup.get("adoption")
    return bool(isinstance(adoption, dict) and adoption.get("kit_paths"))


def settled_setup_run(connection, *, source_sha):
    """The current generation's kit-carrying setup that already delivered the observed head.

    Another setup on that head would only re-stamp its own marker and open a new
    PR; the next step is the branch's own CI proof. A setup without the kit
    (native CI needed configuration) is not settled: installing the kit is next.

    A website verified by its live URL (``website_live_verification.selected``)
    never gets a kit: MLAI's build proof plus the live page prove it. Its merged
    setup is settled without one. Requiring the kit there sent every such merge
    back to a second full setup and pull request (La Vie, 16 Nov 2026).
    """
    from workflow_runs.models import ContentFactoryRun
    from . import website_model_led_setup as model_led
    from .website_live_verification import selected as live_url_selected
    if not source_sha:
        return None
    kit_optional = live_url_selected(getattr(connection, "organization", None))
    rows = ContentFactoryRun.objects.filter(_current_run_scope_filter(connection),
        organization_id=connection.organization_id, workflow="article_system_setup",
        status="completed").order_by("-updated_at")[:10]
    return next((row for row in rows if setup_settled_at(row, source_sha)
        and (kit_optional or setup_installed_kit(row) or model_led.enabled(connection, run=row) and model_led.candidate_for(row.result))
        and str(row.github_repo or "").casefold() == str(connection.github_repo or "").casefold()), None)


def _verified_setup_run_base(run, head_sha, website, *, automatic_approval=False, merged=False):
    """Read the worker's exact approved setup proof before a target exists."""
    from .website_content_files import requires_independent_verification
    if requires_independent_verification(run.result):
        from .website_model_led_setup import reviewed_base
        return reviewed_base(run, head_sha, website, merged=merged)
    from .website_contract import SHA_PATTERN
    saved = scoped_run_contract(run)
    result = run.result if isinstance(run.result, dict) else {}
    setup = result.get("article_system_setup") or {}
    gates = result.get("directory_quality_gates") or {}
    proof = result.get("directory_quality_verification") or {}
    preview = result.get("live_preview") or result.get("livePreview") or {}
    if not all(isinstance(item, dict) for item in (setup, gates, proof, preview)):
        return ""
    base_sha = str(saved.get("expected_source_sha") or "")
    generation = result.get("resume_generation")
    from .website_hosted_build import enabled as hosted_enabled, current_scan_source, valid_hosted_build
    if merged and not base_sha:
        # After the merge the branch points at a new commit. Its generation's
        # historical observation still pins the first setup's original base.
        recorded = str(result.get("source_sha") or "")
        if _source_observed(website, recorded):
            base_sha = recorded
    if not merged and not base_sha and not website.verified_sha:
        # A first-time site has no verified source for Prepare to pin, so its setup
        # is dispatched without expected_source_sha and every merge was refused as
        # "changed" (PawShare setup ccd3ea22, 23 Oct 2026). Such a setup is built
        # from the connection's current scan: accept the run's recorded source only
        # when it is exactly that server-observed scan. The caller still requires
        # GitHub's branch head to equal it.
        recorded = str(result.get("source_sha") or "")
        if recorded and recorded == current_scan_source(website):
            base_sha = recorded
        elif (recorded and not hosted_enabled(website)
                and recorded == observed_source_sha(website)):
            # La Vie setup 6b19e4b1 (16 Nov 2026): the only scan for the generation
            # had incomplete discovery, so current_scan_source was None and every
            # Publish answered 409 although the PR head was the verified preview.
            # The server-observed branch head is the same identity the scan would
            # pin; the caller still requires GitHub's branch head to equal it.
            base_sha = recorded
    hosted = hosted_enabled(website)
    source_matches = base_sha == current_scan_source(website) if hosted else not website.verified_sha or website.verified_sha == base_sha
    build_passed = gates.get("local_build") is True and gates.get("local_build_skipped") is False
    if hosted and gates.get("local_build_skipped") is True:
        build_passed = valid_hosted_build(run, preview, head_sha, website)
    approved_statuses = {"merged"} if merged else SETUP_PR_OPEN_STATUSES
    approved_setup = (run.approval_state == "approved" and result.get("status") in approved_statuses
        and setup.get("status") in approved_statuses)
    pending_setup = (automatic_approval and run.status == "awaiting_approval" and run.approval_state == "approval_required"
        and result.get("status") == "preview_ready" and setup.get("status") == "preview_ready")
    # The preview platform could not run the app, so Content Factory parked the
    # setup for code review and the founder approved the branch diff itself (La Vie
    # setup c12e1329, 23 Oct 2026). That approval stands in for the browser proof;
    # source, local build, source-quality and exact-head checks still apply.
    code_review_setup = bool(not merged and approved_setup and result.get("preview_runtime_unsupported") is True
        and setup.get("preview_runtime_unsupported") is True and proof.get("status") == "code_review_ready")
    adopted_kit = (run.approval_state == "not_required" and result.get("status") == "adopted"
        and setup.get("status") == "adopted" and result.get("adopted") is True and setup.get("adopted") is True
        and result.get("verification_kit_required") is True and result.get("adoption_kit_preview_verified") is True
        and result.get("preview_commit_sha") == head_sha and setup.get("preview_commit_sha") == head_sha
        and result.get("build_verified") is True and result.get("browser_verified") is True
        and setup.get("build_verified") is True and setup.get("browser_verified") is True)
    if (
        run.workflow != "article_system_setup"
        or not (run.status == "completed" and (approved_setup or adopted_kit) or pending_setup)
        or setup.get("setup_run_id") != run.run_id
        or not SHA_PATTERN.fullmatch(base_sha)
        or (not source_matches
            and not (not hosted and (approved_setup or adopted_kit) and _source_observed(website, base_sha)))
        or result.get("source_sha") != base_sha or setup.get("source_sha") != base_sha
        or result.get("branch_commit_sha") != head_sha or setup.get("branch_commit_sha") != head_sha
        or not code_review_setup and (
            preview.get("exactRender") is not True or preview.get("commitSha") != head_sha
            or proof.get("status") != "passed" or proof.get("commit_sha") != head_sha
            or proof.get("preview_identity") != f"commit:{head_sha}"
            or type(proof.get("resume_generation")) is not int or proof.get("resume_generation") != generation
            or gates.get("status") != "passed"
            or any(gates.get(key) is not True for key in ("browser", "visual_style")))
        or not proof.get("task_id") or not proof.get("completed_at")
        or type(generation) is not int or generation < 0
        or type(setup.get("resume_generation")) is not int or setup.get("resume_generation") != generation
        or any(gates.get(key) is not True for key in (
            "dependency_validation", "static_policy", "dom_slot_compliance", "publish_surface",
        ))
        or not (build_passed or (not hosted and (approved_setup or adopted_kit) and not code_review_setup
                and _hosted_build_proven(gates, preview, head_sha)))
        or result.get("manual_quality_gate_override") or setup.get("manual_quality_gate_override")
    ):
        return ""
    return base_sha


def verified_setup_head(run):
    """The exact setup commit this run's own proof verified, or "" without a valid proof."""
    try:
        binding = connection_contract(scoped_run_contract(run))
        website = WebsiteConnection.objects.get(pk=binding["website_connection_id"]) if binding else None
    except (WebsiteAuthorityError, WebsiteConnection.DoesNotExist):
        return ""
    from .website_model_led_setup import ladder_for
    head_sha = str((run.result or {}).get("branch_commit_sha") or ladder_for(run.result).get("head_sha") or "") if isinstance(run.result, dict) else ""
    return head_sha if website and head_sha and _verified_setup_run_base(run, head_sha, website) else ""


def validate_setup_merge_source(run, head_sha):
    """Only merge the precise setup commit whose preview was verified."""
    from .website_contract import SHA_PATTERN
    binding = connection_contract(scoped_run_contract(run))
    if not binding or not SHA_PATTERN.fullmatch(str(head_sha or "")):
        raise WebsiteAuthorityError("setup_verification_required", "Verify this setup pull request before publishing.")
    website = WebsiteConnection.objects.get(pk=binding["website_connection_id"])
    validate_authority(website, scoped_run_contract(run), action="setup", domain=run.domain, github_repo=run.github_repo)
    for target in website.targets.filter(generation=binding["connection_generation"]):
        proof = target.contract.get("verification") or {}
        if proof.get("status") == "preview_verified" and proof.get("source_sha") == head_sha and proof.get("base_sha") == website.verified_sha:
            verify_repository_head(website, website.verified_sha)
            return
    # First-time scaffolds have no accepted publishing target until the setup
    # is merged and the native integration is verified. Their approved worker
    # receipt proves the exact PR head without promoting publishing readiness.
    base_sha = _verified_setup_run_base(run, head_sha, website)
    if base_sha:
        verify_repository_head(website, base_sha)
        return
    raise WebsiteAuthorityError("setup_verification_required", "The setup pull request changed or its exact preview has not passed verification.")


def _require_unarchived_publication(run):
    from .website_removal_manifest import archived_run
    organization_id = getattr(run, "organization_id", None)
    if organization_id and archived_run(organization_id, run):
        raise WebsiteAuthorityError("website_operation_changed", "This article was removed. Open your saved articles.")


def validate_publish_merge_source(run, head_sha, branch):
    """Require the exact article commit recorded by this publishing run.

    Successful checks alone do not authorize an external contributor's later
    push to an MLAI pull request. The merge CAS below this guard must match the
    applied, generation-bound ownership receipt, not merely a result URL.
    """
    from .website_contract import SHA_PATTERN
    binding = connection_contract(scoped_run_contract(run))
    if not binding or not branch or not SHA_PATTERN.fullmatch(str(head_sha or "")):
        raise WebsiteAuthorityError("publish_commit_unverified", "This publication needs an exact recorded repository commit before merging.")
    _require_unarchived_publication(run)
    owned = WebsiteRepositoryMutation.objects.filter(
        connection_id=binding["website_connection_id"],
        generation=binding["connection_generation"], run_id=run.run_id,
        status="applied", branch=branch, head_sha=head_sha,
    ).exists()
    if not owned:
        raise WebsiteAuthorityError("publish_commit_unverified", "The publication pull request changed or its exact commit has no applied ownership receipt. Review and regenerate it before merging.")


def record_publish_merge_intent(run, pull, pr_number, *, action="merge", source_sha=None):
    """Save the approved PR identity before GitHub can emit its merge webhook."""
    from workflow_runs.models import ContentFactoryRun
    binding = scoped_run_contract(run)
    if source_sha is not None and source_sha != binding.get("expected_source_sha"):
        raise WebsiteAuthorityError("publish_commit_unverified","The original publication source changed.")
    head, base = pull.get("head") or {}, pull.get("base") or {}
    with authority_guard(binding, action=action) as website:
        for side in (head, base):
            repo = side.get("repo") or {}
            if (repo.get("id") != website.repository_id
                    or str(repo.get("full_name") or "").casefold() != website.github_repo.casefold()):
                raise WebsiteAuthorityError("publish_commit_unverified", "The publication PR does not belong to the current repository.")
        if base.get("ref") != website.branch:
            raise WebsiteAuthorityError("publish_commit_unverified", "The publication PR targets a different branch.")
        intent = {**contract_for(website), "run_id": run.run_id, "pr_number": pr_number,
            "github_repo": website.github_repo, "base_branch": website.branch,
            "source_sha": source_sha or website.verified_sha, "head_sha": head.get("sha"), "head_branch": head.get("ref"),
            "operation_id": binding.get("operation_id"), "recorded_at": timezone.now().isoformat()}
        locked = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        _require_unarchived_publication(locked)
        locked.result = {**dict(locked.result or {}), "publish_merge_intent": intent}
        from .website_run_authority import event_owned
        locked.save(update_fields=["result"] if event_owned(locked) else ["result", "updated_at"])
        run.result = locked.result
    return intent


def guarded_backend_run_action(action):
    """Fence direct backend GitHub mutations, including background auto-polls."""
    def decorate(method):
        @wraps(method)
        def wrapped(*args, **kwargs):
            run = kwargs.get("run")
            try:
                binding = scoped_run_contract(run)
                if kwargs.get("owner_publish"):
                    binding["run_id"] = run.run_id
                with authority_guard(binding, action=action):
                    pass
                marker = _backend_provider_scope.set((binding, action))
                try:
                    return method(*args, **kwargs)
                finally:
                    _backend_provider_scope.reset(marker)
            except WebsiteAuthorityError as exc:
                return {"outcome": "error", "detail": str(exc), "code": exc.code,
                    "retryable": exc.retryable, "checks": {}, "run": run}
        return wrapped
    return decorate


def authorize_backend_provider_mutation(method, path):
    """Recheck immediately before provider mutation without holding locks in HTTP."""
    scope = _backend_provider_scope.get()
    if scope is None or method.upper() in {"GET", "HEAD", "OPTIONS"}:
        return None
    binding, action = scope
    require_run_not_stopped(binding)
    with authority_guard(binding, action=action) as website:
        from .website_verified_setup_publication import verify_provider_intent
        hosted_ready = verify_provider_intent(website, method, path, binding) if action == "setup" else False
        if current_nested_review_scope() and not hosted_ready:
            intent = _nested_setup_merge_intent.get()
            if intent is None or action != "setup" or method.upper() != "PUT" or (
                    path != f"/repos/{website.github_repo}/pulls/{intent[1]}/merge"):
                raise WebsiteAuthorityError("APPLICATION_ROOT_VERIFICATION_REQUIRED",
                    "This app-folder review can only create its draft through the setup worker.")
            from workflow_runs.models import ContentFactoryRun
            from .website_nested_review import approved_candidate
            current = ContentFactoryRun.objects.select_for_update().filter(pk=intent[0], run_id=binding.get("run_id")).first()
            if current is None or approved_candidate(website, current) != (binding.get("expected_source_sha"), intent[2]):
                raise WebsiteAuthorityError("setup_verification_required", "The approved directory changed before publishing.")
        identifier = binding.get("operation_id")
        op = website.operations.filter(pk=identifier).first() if identifier else None
        if op:
            op.receipt = {**op.receipt, "provider_request": {"method": method.upper(), "path": path},
                "remote_outcome_unknown": True, "repository_modified": None}
            op.save(update_fields=["receipt", "updated_at"])
    require_unlocked_remote_call()
    return identifier


def record_backend_provider_outcome(identifier, *, accepted, payload):
    """Retain accepted or uncertain provider effects even after cancellation."""
    if not identifier:
        return
    with transaction.atomic():
        op = WebsiteConnectionOperation.objects.select_for_update().get(pk=identifier)
        receipt = {key: payload.get(key) for key in ("sha", "merged", "html_url", "number") if isinstance(payload, dict) and key in payload}
        op.receipt = {**op.receipt, "provider_outcome": receipt, "remote_outcome_unknown": not accepted,
            "repository_modified": True if accepted else None, "cancellation_undoes_remote_writes": False}
        op.save(update_fields=["receipt", "updated_at"])


def record_denied_terminal_callback(payload, denial):
    """Persist a current fenced terminal failure even when its callback is denied.

    This narrow observation grants no website capability, config write or worker
    revival. Old consent, old attempts and completed runs remain immutable.
    """
    event = str(payload.get("event_type") or payload.get("event") or "")
    terminal_event = event in TERMINAL_CALLBACK_EVENTS
    terminal_snapshot = not event and payload.get("status") in {"failed", "blocked", "completed"}
    if denial.retryable or not (terminal_event or terminal_snapshot):
        return False
    from .website_operations import validate_operation
    from .run_state import stale_execution_event, merge_reliability_fields
    from workflow_runs.models import ContentFactoryRun
    run_id = str(payload.get("run_id") or payload.get("job_id") or "")
    try:
        received = connection_contract(payload)
    except WebsiteAuthorityError:
        return False
    if not received or not run_id:
        return False
    candidate = ContentFactoryRun.objects.filter(run_id=run_id).first()
    if candidate is None:
        return False
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=candidate.organization_id)
        website = WebsiteConnection.objects.select_for_update().filter(pk=received["website_connection_id"],
            organization_id=candidate.organization_id).first()
        run = ContentFactoryRun.objects.select_for_update().get(pk=candidate.pk)
        from .run_reconciliation import authoritative_run
        if authoritative_run(run):
            return False
        if website is None or website.generation != received["connection_generation"] or website.state not in {"connected", "paused"}:
            return False
        original = connection_contract(run.run_request or {})
        if not original or any(original.get(key) != value for key, value in received.items()) or run.status in {"completed", "cancelled", "denied"}:
            return False
        try:
            if stale_execution_event(run.result or {}, payload, saved_status=run.status):
                return False
            validate_operation(website, {**(run.run_request or {}), **payload})
        except (WebsiteAuthorityError, ValueError):
            return False
        failure = payload.get("failure") if isinstance(payload.get("failure"), dict) else {}
        failure = {**failure, "code": failure.get("code") or payload.get("error_code") or denial.code,
            "callback_denial_code": denial.code, "retryable": False}
        run.result = {**merge_reliability_fields(run.result or {}, payload), "failure": failure,
            "error_code": failure["code"], "callback_rejection": {"code": denial.code, "detail": str(denial),
                **({"raise_site": denial.raise_site} if getattr(denial, "raise_site", None) else {})}}
        run.status = "blocked" if event == "generation_blocked" or payload.get("status") == "blocked" else "failed"
        run.resume_available = False
        run.error = str(payload.get("error") or payload.get("error_message") or str(denial))
        run.save(update_fields=["result", "status", "resume_available", "error", "updated_at"])
        return True
