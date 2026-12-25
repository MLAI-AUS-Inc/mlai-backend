"""The canonical, company-scoped, resumable website/articles journey (v2)."""

from .activation import mapping
from .website_contract import evidence_digest
from .website_discovery import discovery_snapshot, current_inventory
from .website_article_preview import preview_choice
from .website_operations import deletion_epoch, operation_summary
from .website_prepare_setup_cap import held_for_staff
from .activation import VERIFICATION_MAX_AGE
from .article_publication_policy import can_publish_article
from django.utils import timezone
from datetime import timedelta

# The button names the action; the step's reason sentence travels beside it.
NEXT_ACTION_LABELS = {"verify-access": "Check GitHub access", "scan": "Scan repository",
    "permissions": "Review GitHub permissions", "setup": "Set up articles",
    "ci-attestation": "Recheck verification", "verify": "Verify website", "prepare": "Check website again"}
# Cleanup, re-verification and dispatch follow-ups run in the background and can
# stay queued for days. None of them is the owner's current website operation.
BACKGROUND_OPERATION_ACTIONS = ("goal-alert", "cancel-operation", "source-reverify", "worker_followup", "superseded-setup-cleanup", "live-status")
# While the server re-checks a website's source, the proof that check renews is
# reported as running instead of as an action for the owner to take.
SOURCE_CHECK_FACTS = {"inventory": "scan", "verification": "preview", "deployment": "activation"}
SOURCE_CHECK_WINDOW = timedelta(hours=24)
SOURCE_CHANGED_REASON = "Checking your latest website changes."
SOURCE_RECHECK_REASON = "Checking your website again."
# Proof a live-URL verified (new-journey) website never needs: no workflow file
# is written and no CI artifact is read.
LIVE_URL_SKIPPED_REQUIREMENTS = frozenset({"workflows_permission", "ci_artifact_digest"})


def live_status_projection(*, deployed, ready, watch=None):
    """The owner's ``liveStatus`` (``website_live_status.project``); never a gate."""
    from .website_live_status import project
    return project(deployed=deployed, ready=ready, watch=watch)


def fact(complete=False, *, code="", reason="", status=None, verified_at=None, operation=None):
    """Expose a finite state; a saved credential is never an active check."""
    return {"status": status or ("complete" if complete else "needs_action"), "reasonCode": "" if complete else code,
        "reason": "" if complete else reason, "verifiedAt": verified_at, "operationId": operation}


def project_journey(*, company_id, domain, website=None, capabilities=None, discovery=None, target=None, operation=None, epoch=0, proof=None, source_runs=None, ci_source_runs=None, permissions=None, setup_pull_request=None, source_check=None, live_watch=None, owner_view=False):
    """Project verified facts without interpreting legacy completion ticks.

    ``source_check`` names the server's own re-check of the current source,
    still in flight, for the owner's view only: preparation keeps acting on the
    unmasked facts.

    With ``proof["readyOnMerge"]`` (ARTICLES_READY_ON_MERGE_ENABLED), MLAI's own
    proof of the merged source completes the live route step and allows
    publishing; whether the founder's host serves it is ``liveStatus`` only,
    built from ``live_watch`` (``website_live_status.summary``).
    """
    website, capabilities, target = mapping(website), mapping(capabilities), mapping(target)
    setup_pr = mapping(setup_pull_request)
    discovery = discovery or discovery_snapshot({})
    target_contract = mapping(target.get("contract"))
    proof = mapping(proof)
    authoring_supported = target.get("adapter") != "custom_contract_v1" and target_contract.get("delivery_adapter") != "custom_contract_v1"
    grants = mapping(permissions) if permissions is not None else {"workflows": True, "checks": True, "statuses": True}
    from .website_registry_verification import needs_registry_recheck
    deployment = mapping(target.get("deployment_receipt"))
    # A completed live receipt can age out of the journey while the verified
    # target is still Ready on merge. Only reopen an unresolved target.
    registry_recheck = (proof.get("liveVerificationSelected") is True
        and not mapping(website.get("capabilities")).get("publishingReady")
        and needs_registry_recheck(target_contract, deployment))
    verified = bool(capabilities.get("canGenerateArticle") and authoring_supported and not registry_recheck)
    access = bool(capabilities.get("repositoryAccessVerified"))
    account_access = bool(capabilities.get("accountAccessVerified", access))
    # A read that made no GitHub check (bootstrap never probes; a verified
    # check is cached for 15 minutes) leaves saved access unknown. The owner
    # sees the saved connection as connected rather than as a step to redo;
    # every write still probes GitHub before it runs.
    # article_capabilities reports that unknown as "github_verification_required".
    # Only owner reads mask it: preparation still sees the unchecked account and
    # runs its own forced verify-access step before choosing work.
    saved_access = bool(owner_view and not access and capabilities.get("reasonCode") == "github_verification_required"
        and website.get("status") == "connected" and website.get("repositoryId"))
    write_access = bool(capabilities.get("repositoryWriteVerified", access))
    connected = website.get("status") == "connected"
    policy = mapping(website.get("writePolicy"))
    write_allowed = connected and policy.get("allowed") is True
    deployed = bool(not registry_recheck and deployment.get("status") == "passed" and deployment.get("source_sha") == website.get("verifiedSha")
        and deployment.get("connection_generation") == website.get("connectionGeneration") and deployment.get("target_id") == target.get("key")
        and deployment.get("public_url") and deployment.get("checked_at"))
    # MLAI's own proof stands in for the host's deployment (plan step 8).
    publishable = deployed or (proof.get("readyOnMerge") is True and verified)
    live_ready = can_publish_article(integration_verified=verified,
        write_verified=capabilities.get("repositoryWriteVerified") is True and write_allowed,deployment_verified=publishable)
    reason_code = capabilities.get("reasonCode") or "integration_required"
    reason = capabilities.get("reason") or "Prepare and verify your articles integration."
    if not authoring_supported:
        reason_code = "publishing_adapter_required"
        reason = "Build proof only; articles stay portable until a publishing adapter is connected."
    elif setup_pr and not verified:
        # The open setup pull request is the integration; publishing it comes before any rescan.
        reason_code = "setup_pr_unmerged"
        reason = "Your articles setup pull request is ready. Review the changes, then publish."
    running = operation and operation.get("state") in {"pending", "running", "verifying", "applying"}
    op_id = operation.get("id") if operation else None
    adapter = target.get("adapter") or target_contract.get("delivery_adapter") or proof.get("verifiedAdapter")
    certified = bool(proof.get("buildVerified", verified))
    custom_certified = bool(certified and adapter == "custom_contract_v1")
    native_certified = bool(certified and adapter in {"react_article_system", "next_pages_router", "next_app_router", "react_router", "astro_content", "static_markdown", "hook_materialized", "react_component", "react_json_collection", "mdx_file", "markdown_file", "hook_bundle", "document_file", "stack_native", "registry_entry", "native_article_composer"})
    native_path = next((path for path in discovery.get("supportPaths", []) if isinstance(path, dict) and path.get("id") == "native"), {})
    current_source = capabilities.get("repositorySourceSha") or website.get("verifiedSha")
    inventory_stale = bool(discovery.get("complete") and current_source and discovery.get("sourceSha") != current_source)
    verification_stale = proof.get("verificationStale") is True
    # Current verification paths use in-repository CI. Once its proof is
    # current, publishing needs neither workflow-file writes nor CI reads.
    hosted_selected = proof.get("hostedVerificationSelected") is True
    # New-journey sites are verified by their live blog page (IF-P1-16): no
    # workflow file, no CI read and no CI attestation is ever needed for them.
    live_selected = proof.get("liveVerificationSelected") is True
    workflow_needed = not hosted_selected and not live_selected and not proof.get("integrationVerified", verified)
    ci_attestation_needed = not live_selected and proof.get("ciAttestationRequired") is True and not deployed
    ci_read_needed = not hosted_selected and not live_selected and (not proof.get("buildVerified", verified) or verification_stale or ci_attestation_needed)
    workflow_missing = workflow_needed and grants.get("workflows") is not True
    ci_missing = ci_read_needed and not (grants.get("checks") is True and grants.get("statuses") is True)
    permissions_ready = not (workflow_missing or ci_missing)
    # A grant probe covers both profiles. Its older permission diagnostic may
    # describe a grant this action does not use; only provider failures carry
    # over to the action-specific fact.
    grant_lookup_failed = grants.get("reasonCode") in {"github_unavailable", "github_access_required", "github_repository_transient",
        "github_permission_payload_invalid", "github_permission_identity_mismatch", "github_platform_credentials_invalid",
        "github_access_unverified", "github_provider_payload_invalid"}
    permission_code = grants.get("reasonCode") if grant_lookup_failed else (
        "github_workflow_permission_required" if workflow_missing else "github_ci_evidence_permission_required")
    missing_ci = [name for key, name in (("checks", "Checks: read"), ("statuses", "Commit statuses: read")) if grants.get(key) is not True]
    permission_reason = (grants.get("reason") if grant_lookup_failed else "") or (
        "Approve Workflows: write to install or update .github/workflows/mlai-articles-verification.yml." if workflow_missing
        else f"Approve {' and '.join(missing_ci)} to read the current in-repository CI result.")
    prerequisites = {
        "account": fact(account_access or saved_access, code="github_access_required", reason="Check saved GitHub access."),
        "repository": fact((access or saved_access) and bool(website.get("repositoryId")), code="repository_required", reason="Select and verify your website repository."),
        "inventory": fact(bool(discovery.get("complete")) and not inventory_stale,
            code="scan_stale" if inventory_stale else "scan_required", reason="Scan the current repository.", status="stale" if inventory_stale else None),
        "permissions": fact(permissions_ready, code=permission_code, reason=permission_reason),
        "integration": fact(proof.get("integrationVerified", verified), code=reason_code, reason=reason,
            status="blocked" if not write_allowed and not proof.get("integrationVerified", verified) else None),
        "verification": fact(proof.get("buildVerified", verified) and not ci_attestation_needed,
            code="ci_attestation_required" if ci_attestation_needed else "verification_stale" if verification_stale else reason_code,
            reason="Authenticate native CI proof for this exact target and operation." if ci_attestation_needed else
                "Your website's publishing verification is out of date." if verification_stale else reason,
            status="stale" if verification_stale else None, verified_at=capabilities.get("verifiedAt")),
        "deployment": fact(publishable, code="deployment_verification_required", reason="Verify the deployed public articles route.", verified_at=deployment.get("checked_at")),
    }
    step_facts = [("startup", "Startup details", fact(bool(company_id))), ("github", "GitHub access", prerequisites["account"]),
        ("repository", "Website repository", prerequisites["repository"]), ("scan", "Repository inventory", prerequisites["inventory"]),
        ("permissions", "GitHub workflow permissions", prerequisites["permissions"]),
        ("integration", "Articles integration", prerequisites["integration"]),
        ("preview", "Build and render verification", prerequisites["verification"]),
        ("activation", "Live articles route", prerequisites["deployment"]), ("articles", "Write articles", fact(verified, code=reason_code, reason=reason))]
    steps = [{"id": key, "label": label, **value, "runId": operation.get("runId") if operation and key in {"scan", "integration", "preview"} and operation.get("action") == "workflow" else None} for key, label, value in step_facts]
    allowed = ["verify-access"] if website else []
    if account_access:
        allowed.append("github-revoke")
    if website:
        prepare_held = bool(operation and operation.get("action") == "prepare"
            and held_for_staff(operation.get("state"), mapping(operation.get("receipt"))))
        allowed += ["disconnect", "reset", "purge", "reconcile", "github-revoke"]
        if connected and write_access and write_allowed and (not prepare_held or operation.get("state") == "cancelled"):
            allowed.append("prepare")
        if access:
            if not permissions_ready:
                allowed.append("permissions")
            allowed += ["custom-contract", "ci-attestation"]
        allowed += ["scan", "pause"] if connected else ["reconnect"]
        if write_allowed and write_access:
            allowed.append("setup")
            if not verification_stale and not registry_recheck:
                allowed.append("verify")
        if website.get("hasMutationHistory"):
            allowed.append("cleanup")
        if proof.get("cleanupAwaitingDeployment") or operation and operation.get("action") == "cleanup" and operation.get("state") == "awaiting_deployment":
            allowed.append("verify-cleanup")
        if operation and not prepare_held and ((running and operation.get("action") == "workflow") or (operation.get("action") == "prepare" and operation.get("state") in {"pending", "running", "needs_user", "needs_attention"})):
            allowed.append("cancel-operation")
    actions = [{"id": action, "label": action.replace("-", " ").capitalize(), "method": "POST",
        "path": "/api/v1/my-startup/vibe-marketing/" + ("scan" if action == "scan" else "article-system-setup" if action == "setup" else "website-connection/" + action),
        "enabled": True, "reasonCode": "", "requiresConfirmation": action in {"disconnect", "reset", "purge", "cleanup", "github-revoke"}} for action in dict.fromkeys(allowed)]
    for action in actions:
        if action["id"] == "permissions":
            action.update(label="Review GitHub permissions", method="GET", path=grants.get("settingsUrl") or "", enabled=bool(grants.get("settingsUrl")))
        if action["id"] == "verify-cleanup":
            action["operationId"] = proof.get("cleanupOperationId") or op_id
            action["params"] = {"operation_id": action["operationId"]}
    next_step = next((step for step in steps if step["status"] != "complete"), None)
    action_id = {"github": "verify-access", "repository": "verify-access", "scan": "scan", "permissions": "permissions", "integration": "setup",
        "preview": "ci-attestation" if verification_stale else "verify", "activation": "verify"}.get(next_step["id"] if next_step else "")
    if action_id == "verify" and registry_recheck:
        # The direct verify endpoint requires saved CI. Preparation checks the
        # live listing and missing article together under the owner's consent.
        action_id = "verify-access" if saved_access else "prepare"
    if action_id == "ci-attestation" and "prepare" in allowed:
        # Expired proof of an installed integration is renewed by the server's
        # own re-check: preparation re-reads the sealed CI check and the live
        # route. Pasting exported CI evidence stays a support action.
        action_id = "prepare"
    next_action = {"id": action_id, "label": NEXT_ACTION_LABELS[action_id], "step": next_step["id"],
        "reason": next_step["reason"]} if next_step and action_id in allowed else None
    if next_action and action_id == "prepare":
        next_action["params"] = {"retry": True}
    if next_action and setup_pr and next_step["id"] in {"scan", "integration"}:
        # MLAI Chat opens the saved setup run for "Review setup changes", where Publish
        # lives. Until preparation returns to this PR, the setup page's Prepare does.
        next_action = {**next_action, "setupRunId": setup_pr.get("runId"),
            "label": "Review setup changes" if setup_pr.get("savedSetup") else "Return to your setup pull request"}
    checking = mapping(source_check)
    checking = {"status": "running", "reason": checking.get("reason") or SOURCE_CHANGED_REASON,
        "operationId": checking.get("operationId")} if checking and write_allowed and not setup_pr \
        and prerequisites["integration"]["status"] == "complete" else None
    if checking:
        # A pushed source is re-scanned and re-verified automatically. Until that
        # check settles, its proof is being checked, not waiting on the owner;
        # only a failed check offers an action. Reason codes stay the facts'.
        for key in SOURCE_CHECK_FACTS:
            if prerequisites[key]["status"] in {"needs_action", "stale"}:
                prerequisites[key] = {**prerequisites[key], **checking}
        for step in steps:
            if (step["id"] in SOURCE_CHECK_FACTS.values() or step["id"] == "articles") and step["status"] in {"needs_action", "stale"}:
                step.update(checking)
        if next_step and next_step["status"] == "running":
            next_action = None
    source_checking = bool(checking and any(step["status"] == "running" for step in steps))
    repository = {"id": website.get("repositoryId"), "name": website.get("githubRepo", ""), "branch": website.get("branch", ""),
        "appRoot": website.get("appRoot", ""), "sourceSha": website.get("verifiedSha") or discovery.get("sourceSha"), "targetId": target.get("key"),
        "observedSourceSha": capabilities.get("repositorySourceSha"),
        "publicRoute": target_contract.get("route_path") or target_contract.get("public_path") or None,
        "framework": ((target_contract.get("framework") or target_contract.get("detected_framework")) if target.get("sourceSha", website.get("verifiedSha")) == current_source else None)
            or (discovery.get("framework") if discovery.get("sourceSha") == current_source else None),
        "contentPath": target_contract.get("content_path") or target_contract.get("content_dir") or None}
    return {"version": 2, "companyId": str(company_id), "domain": domain,
        "revision": evidence_digest({"website": website, "capabilities": capabilities, "discovery": discovery, "operation": operation}),
        "connectionId": website.get("connectionId"), "connectionGeneration": website.get("connectionGeneration"),
        "proofContract": {"version": 1, "requirements": [requirement for requirement in ("pinned_source_sha", "safe_publish_target",
            "build_proof", "browser_proof", "workflows_permission", "ci_artifact_digest", "live_verification")
            if not live_selected or requirement not in LIVE_URL_SKIPPED_REQUIREMENTS]},
        "configurationRevision": website.get("configurationVersion", 0), "deletionEpoch": epoch, "repository": repository,
        "pricing": {"setupPoints": 0, "requiredPoints": 0, "free": True},
        "policy": {"allowed": write_allowed, "reasonCode": "" if write_allowed else reason_code, "reason": "" if write_allowed else reason},
        "reasonCode": "" if verified else reason_code, "reason": "" if verified else checking["reason"] if source_checking else reason,
        "prerequisites": prerequisites, "steps": steps,
        "capabilities": {"canRead": access, "canScan": bool(access and connected), "canPrepare": "setup" in allowed,"repositoryWriteVerified":capabilities.get("repositoryWriteVerified") is True,
            "canPreview": bool(mapping(website.get("capabilities")).get("previewSupported") and write_allowed),
            "canGeneratePortableDraft": bool(capabilities.get("canGeneratePortableDraft", company_id)), "canGenerateArticle": verified, "canOpenPublicationPr": verified,
            "canPublishArticle": live_ready, "canMerge": bool(write_allowed and proof.get("reviewedMergeReady")), "canDisconnect": bool(website), "canPurge": bool(website), "canCleanup": "cleanup" in allowed},
        "allowedActions": list(dict.fromkeys(allowed)), "actions": actions, "nextAction": next_action,
        "setupPullRequest": setup_pr or None,
        "liveStatus": live_status_projection(deployed=deployed, ready=live_ready, watch=live_watch),
        "articlePreview": preview_choice(discovery, stale=inventory_stale),
        "discovery": discovery, "githubPermissions": grants, "operation": operation, "sourceRuns": source_runs or [], "ciSourceRuns": ci_source_runs or source_runs or [],
        "support": {"native": {"available": native_certified or native_path.get("status") == "available", "certified": native_certified,
                "reasonCode": "" if native_certified else "native_verification_required" if native_path.get("status") == "available" else "adapter_required",
                "reason": native_path.get("reason") or "A verified framework adapter is required."},
            "portable": {"available": bool(capabilities.get("canGeneratePortableDraft", company_id))},
            "customContract": {"available": bool(website and access), "certified": custom_certified, "reasonCode": "" if custom_certified else "reviewed_contract_required",
                "generationRequirements": ([] if mapping(website.get("capabilities")).get("templatesValid") else ["reviewed_article_template", "live_artifact_marker"]) + ([] if authoring_supported else ["registered_publishing_adapter"]),
                "action": "custom-contract", "path": "/api/v1/my-startup/vibe-marketing/website-connection/custom-contract"},
            "customerCi": {"available": bool(website and access), "certified": False, "reasonCode": "ci_attestation_required",
                "action": "ci-attestation", "path": "/api/v1/my-startup/vibe-marketing/website-connection/ci-attestation"},
            "cms": {"available": False, "reasonCode": "adapter_required"}}}


def ci_source_run(row, connection, operation):
    """Project only an actual fenced custom verification child, not articles."""
    request = mapping(row.run_request)
    if (not operation or operation.payload.get("workflow") != "native_verification"
            or operation.generation != connection.generation or operation.connection_id != connection.pk
            or operation.state in {"cancelled", "denied", "deleted"}
            or request.get("operation_id") != str(operation.pk) or operation.payload.get("run_id") != row.run_id
            or operation.payload.get("source_run_id") != request.get("source_run_id")
            or not request.get("source_run_id")
            or request.get("operation_attempt") != operation.payload.get("attempt", 1)
            or request.get("deletion_epoch") != deletion_epoch(connection)):
        return None
    return {"runId": row.run_id, "workflow": "native_verification", "status": row.status,
        "operationId": request["operation_id"], "operationAttempt": request["operation_attempt"],
        "deletionEpoch": request["deletion_epoch"], "baselineSha": request.get("expected_source_sha"),
        "targetId": request.get("target_id"), "contractDigest": request.get("contract_digest"),
        "sourceRunId": request["source_run_id"], "connectionId": str(connection.pk),
        "connectionGeneration": connection.generation, "repositoryId": connection.repository_id}


def build_proof_fresh(connection, target, capabilities, *, now=None, ignore_age=False):
    """Check proof age and live source independently from publication policy.

    ``ignore_age`` (the journey under the readiness recheck rules) keeps the
    source and future-stamp checks but not the seven-day age.
    """
    now = now or timezone.now()
    if (target is None or target.source_sha != connection.verified_sha
            or capabilities.get("repositorySourceSha") not in (None, "", connection.verified_sha)
            or capabilities.get("repositoryBranch") not in (None, "", connection.branch)):
        return False
    target_stamp = target.verified_at
    if not target_stamp and mapping(mapping(target.contract).get("verification")).get("status") == "preview_verified":
        # A reviewed PR preview has build/browser proof but intentionally has
        # no publication verified_at until that source reaches the main branch.
        from .incident_guards import proof_stamp
        target_stamp = proof_stamp(mapping(target.contract).get("verification"))
    return all(stamp and (ignore_age or now - VERIFICATION_MAX_AGE <= stamp) and stamp <= now + timedelta(minutes=5)
        for stamp in (target_stamp, connection.last_verified_at))


def deployment_receipt_current(receipt, *, now=None):
    """A live-route receipt counts within the same age limit publication enforces."""
    from .incident_guards import proof_stamp
    now = now or timezone.now()
    stamp = proof_stamp(mapping(receipt), now=now)
    return bool(stamp and now - VERIFICATION_MAX_AGE <= stamp)


def current_operation(connection, *, company_id=None):
    """The owner's current website operation in this generation, if any.

    A live preparation or the disconnect of a disconnected site always wins.
    Cleanup left over from a disconnect remains historical once the site is
    connected again. A stopped preparation stays until newer owner work starts.
    """
    current = connection.operations.filter(generation=connection.generation)
    if connection.state != "disconnected":
        current = current.exclude(action="disconnect")
    if company_id is not None:
        from django.db.models import Q
        from .website_lifecycle import current_lifecycle
        current = current.filter(Q(payload__company_id=str(company_id)) | Q(payload__company_id__isnull=True) | Q(payload__company_id=""))
        active = current_lifecycle(current)
        if active is not None:
            return active
    actions = ["prepare", "disconnect"]
    if company_id is not None:
        actions.extend(["reset", "remove-articles", "purge", "revoke", "pause", "cleanup"])
        # Finished single-article actions and cancelled reviews leave setup authority unchanged.
        current = current.exclude(action="remove-articles", state="cancelled").exclude(
            action="remove-articles", state="completed", payload__scope__in=["article", "withdraw"])
        if connection.state == "connected":
            current = current.exclude(action="pause")
    latest = current.filter(action__in=actions).order_by("-created_at").first()
    if latest is None or latest.state == "cancelled":
        newer = current.exclude(action__in=BACKGROUND_OPERATION_ACTIONS)
        if latest is not None:
            newer = newer.filter(created_at__gt=latest.updated_at)
        latest = newer.order_by("-created_at").first() or latest
    return latest


def cleanup_history(rows):
    """Expose bounded cleanup outcomes without provider bodies or new authority."""
    result = []
    for row in rows:
        receipt = mapping(row.get("receipt"))
        retained = (mapping(receipt.get("repository_cleanup")).get("status") == "superseded"
            and mapping(receipt.get("repository_cleanup")).get("retained") is True)
        pending = receipt.get("remote_cleanup_pending") is True and row.get("state") != "completed"
        if not pending and not retained:
            continue
        completed = receipt.get("completed_steps")
        completed = completed if isinstance(completed, list) else []
        failures = mapping(receipt.get("cleanup_step_failures"))
        repository_failures = [mapping(failures.get(step)) for step in ("repository_refs", "cleanup_pr")
            if step not in completed and mapping(failures.get(step))] if not retained else []
        access_required = any(failure.get("code") == "GITHUB_ACCESS_REQUIRED"
            and failure.get("http_status") in (401, 403, 404) for failure in repository_failures)
        refunds = receipt.get("refund_pending_run_ids")
        result.append({"id": str(row["id"]), "action": row["action"], "state": row["state"],
            "generation": row["generation"], "pending": pending,
            "needsAttention": pending and row["state"] == "needs_attention",
            "repositoryRemovalRetained": retained, "repositoryAccessRequired": access_required,
            "repositoryServiceCheckRequired": bool(repository_failures) and not access_required,
            "refundPending": bool(isinstance(refunds, list) and refunds)
                or ("refunds" not in completed and bool(mapping(failures.get("refunds")))),
            "previewCleanupStopped": pending and receipt.get("cleanup_stop_reason")
                in ("preview_cleanup_abandoned", "preview_cleanup_budget_invalid")})
        if len(result) == 10:
            break
    return result


def cleanup_history_for_connection(connection, latest):
    """Keep old service failures and retained removals visible without new actions."""
    from django.db.models import Q
    pending = Q(receipt__remote_cleanup_pending=True) & ~Q(state="completed")
    retained = Q(action="disconnect", receipt__repository_cleanup__status="superseded",
        receipt__repository_cleanup__retained=True)
    rows = connection.operations.filter(action__in=["disconnect", "reconnect", "rotate", "purge", "cancel-operation"]).filter(
        pending | retained).exclude(pk=getattr(latest, "pk", None)).order_by("-created_at").values(
            "id", "action", "state", "generation", "receipt")[:10]
    return cleanup_history(rows)


def source_check_in_flight(connection, latest, capabilities=None, *, now=None):
    """The server's unsettled re-check of this website's source, if any.

    That is a preparation reopened for the source, or the background check a
    push queued (which also runs when no preparation could be reopened). A
    check that has failed without retry, or that is a day old, is not reported:
    its facts then ask the owner to act.
    """
    now = now or timezone.now()
    since = now - SOURCE_CHECK_WINDOW
    check = None
    if (latest is not None and latest.action == "prepare" and latest.state in {"pending", "running"}
            and mapping(latest.payload).get("source_reverify") and latest.updated_at and latest.updated_at >= since):
        check = latest
    else:
        queued = connection.operations.filter(generation=connection.generation, action="source-reverify", state="pending",
            created_at__gte=since).order_by("-created_at")[:5]
        check = next((row for row in queued if mapping(row.receipt).get("retryable") is not False), None)
    if check is None:
        return None
    observed = mapping(capabilities).get("repositorySourceSha") or ""
    changed = (any(mapping(item).get("code") == "repository_source_changed" for item in connection.blockers or [])
        or observed not in ("", connection.verified_sha)
        or mapping(check.payload).get("source_sha") not in (None, "", connection.verified_sha))
    return {"operationId": str(check.pk), "reason": SOURCE_CHANGED_REASON if changed else SOURCE_RECHECK_REASON}


def journey_for_context(context, config, *, capabilities=None, owner_view=False):
    """Load current-generation facts only; authenticated account probes stay live.

    ``owner_view`` reports the server's own in-flight source re-check as running
    for the owner; preparation reads the unmasked journey to choose its step.
    """
    from .website_connections import summary_for
    if capabilities is None:
        from .vibe_marketing_views import _article_capabilities_for_context
        capabilities = _article_capabilities_for_context(context, config)
    website = summary_for(config, company_id=context.company.pk)
    connection = config.website_connection
    discovery, target, operation, epoch, proof, source_runs, ci_source_runs = None, None, None, 0, {}, [], []
    source_check = None
    live_watch = None
    if connection:
        website["hasMutationHistory"] = connection.repository_mutations.exists()
        discovery = current_inventory(connection)
        selected = connection.targets.filter(generation=connection.generation, target_key=config.default_publish_target_id).first() if config.default_publish_target_id else None
        preview_target = selected or connection.targets.filter(generation=connection.generation, source_sha=connection.verified_sha).order_by("-updated_at").first()
        deployment = connection.operations.filter(generation=connection.generation, action="deployment-verify", state="completed",
            payload__source_sha=connection.verified_sha, payload__target_id=config.default_publish_target_id).order_by("-created_at").first()
        if deployment and selected and (deployment.receipt.get("artifact_digest") != mapping(selected.contract.get("live_marker")).get("value")
                or deployment.receipt.get("contract_digest") != selected.contract.get("contract_digest")):
            deployment = None
        if deployment and not deployment_receipt_current(deployment.receipt):
            # Publication refuses an expired live receipt (live_deployment_verified),
            # so the journey must not report it as a complete deployment either.
            deployment = None
        target = {"key": selected.target_key, "sourceSha": selected.source_sha, "adapter": selected.adapter, "contract": selected.contract, "deployment_receipt": deployment.receipt if deployment else {}} if selected else None
        preview_proof = mapping(mapping(preview_target.contract).get("verification")) if preview_target else {}
        prepared = bool(preview_target and preview_target.source_sha == connection.verified_sha and preview_proof.get("status") in {"passed", "verified", "preview_verified"})
        from .website_readiness_rules import age_waived
        fresh = prepared and build_proof_fresh(connection, preview_target, capabilities, ignore_age=age_waived(connection))
        from .website_verification import current_ci_attestation
        from .website_live_verification import applicable as live_url_applicable, selected as live_url_selected
        # Live-URL proof stands in for CI only where activation accepts it: a
        # target that needs sealed execution proof keeps the CI requirements.
        live_selected = live_url_selected(getattr(context, "organization", None)) and (
            selected is None or live_url_applicable(selected))
        # MLAI's own build and render proof is enough for every cohort: the
        # founder's CI and host are not asked to prove it again.
        # A target that needs sealed execution proof keeps asking for it.
        from .website_live_status import enabled as ready_on_merge_enabled
        from .website_sealed_workflow import required as sealed_required
        from . import website_model_led_setup as model_led
        recipe = selected is not None and selected.adapter == model_led.ADAPTER
        ready_on_merge = not recipe and ready_on_merge_enabled() and not (selected is not None and sealed_required(connection, selected))
        proof = {"integrationVerified": prepared, "buildVerified": fresh, "verificationStale": prepared and not fresh,
            "verifiedAdapter": preview_target.adapter if fresh else None,
            "ciAttestationRequired": bool(not recipe and not live_selected and not ready_on_merge and fresh
                and current_ci_attestation(connection, selected, capabilities=capabilities) is None)}
        if ready_on_merge:
            proof["readyOnMerge"] = True
            from .website_live_status import summary as live_summary, watch_for
            live_watch = live_summary(watch_for(connection))
        if live_selected:
            proof["liveVerificationSelected"] = True
        cleanup = connection.operations.filter(generation=connection.generation, action="cleanup", state="awaiting_deployment").order_by("-created_at").first()
        if cleanup:
            proof.update(cleanupAwaitingDeployment=True, cleanupOperationId=str(cleanup.pk))
        proof["reviewedMergeReady"] = connection.repository_mutations.filter(generation=connection.generation, status="applied").exclude(head_sha="").exists() and bool(connection.capabilities.get("previewSupported"))
        latest = current_operation(connection, company_id=context.company.pk) if owner_view else current_operation(connection)
        from .website_hosted_verification import enabled as hosted_enabled
        from .website_setup_consent import valid as valid_consent
        from .website_goal import scope_matches, scope_for
        saved_goal = mapping(mapping(getattr(latest, "receipt", None)).get("goal"))
        if hosted_enabled(connection) and valid_consent(saved_goal) and scope_matches(saved_goal.get("scope"), scope_for(connection, context.company.pk)):
            proof["hostedVerificationSelected"] = saved_goal["consent"]["answers"]["ci_mode"] == "hosted"
        from website_adapter import on_new_path
        newer = on_new_path(connection)
        # The newer way says itself what it does. The older end of a connection only tidies up behind it.
        operation = operation_summary(latest) if latest and not newer else None
        if owner_view:
            from .website_preview_progress import prepare_build_progress
            build_progress = prepare_build_progress(latest, connection)
            if build_progress is not None and operation is not None:
                operation["receipt"] = {**operation["receipt"], "preview_build": build_progress}
            user = getattr(getattr(context, "profile", None), "user", None)
            if (user is not None and user.pk == connection.authorized_by_id and operation is not None
                    and mapping(website.get("writePolicy")).get("allowed") is True):
                from .website_setup_restart import offer as recovery_offer
                recovery = recovery_offer(latest, config, company_id=context.company.pk, user=user)
                if recovery:
                    operation["receipt"] = {**operation["receipt"], **recovery}
                from .website_setup_refresh import offer
                refresh_setup = offer(latest, connection)
                if refresh_setup:
                    operation["receipt"] = {**operation["receipt"], "refresh_setup": refresh_setup}
            source_check = source_check_in_flight(connection, latest, capabilities)
        epoch = deletion_epoch(connection)
        from workflow_runs.models import ContentFactoryRun
        source_rows = list(ContentFactoryRun.objects.filter(organization=context.organization,
                workflow__in=["repo_scan", "content_factory_scan", "article_system_setup"],
                run_request__website_connection_id=str(connection.pk), run_request__connection_generation=connection.generation,
                run_request__operation_id__isnull=False, run_request__operation_attempt__isnull=False, run_request__deletion_epoch__isnull=False)
                .exclude(status__in=["cancelled", "denied"]).exclude(run_request__source_run_id__isnull=False).order_by("-updated_at")[:12])
        source_runs = [{"runId": row.run_id, "workflow": row.workflow, "status": row.status,
            "operationId": row.run_request.get("operation_id"), "operationAttempt": row.run_request.get("operation_attempt"),
            "deletionEpoch": row.run_request.get("deletion_epoch"), "baselineSha": row.run_request.get("expected_source_sha"),
            "connectionId": str(connection.pk), "connectionGeneration": connection.generation, "repositoryId": connection.repository_id}
            for row in source_rows]
        verifier_operations = {str(row.pk): row for row in connection.operations.filter(generation=connection.generation,
            action="workflow", payload__workflow="native_verification").exclude(state__in=["cancelled", "denied", "deleted"])}
        verifier_runs = ContentFactoryRun.objects.filter(organization=context.organization,
                run_request__website_connection_id=str(connection.pk), run_request__connection_generation=connection.generation,
                run_request__source_run_id__isnull=False, run_request__operation_id__isnull=False,
                run_request__operation_id__in=list(verifier_operations),
                run_request__operation_attempt__isnull=False, run_request__deletion_epoch__isnull=False)
        ci_source_runs = [projection for row in verifier_runs.exclude(status__in=["cancelled", "denied"]).order_by("-updated_at")[:12]
            if (projection := ci_source_run(row, connection, verifier_operations.get(row.run_request.get("operation_id"))))] + source_runs
    from .website_github_permissions import installation_grants
    # The newer way finds out itself what it may do at GitHub. Here it's six questions, one after the other, before the
    # page shows anything.
    grants = installation_grants(connection) if connection and not newer else None
    setup_pull_request = None
    if connection:
        from .website_connections import open_setup_pr_run
        from .vibe_marketing_views import _pull_request_number_from_run
        run = open_setup_pr_run(connection, source_sha=mapping(capabilities).get("repositorySourceSha") or "")
        if run:
            result = mapping(run.result)
            setup = mapping(result.get("article_system_setup"))
            pending = mapping(mapping(getattr(config, "article_system", None)).get("pending_article_system_setup"))
            setup_pull_request = {"runId": run.run_id, "prNumber": _pull_request_number_from_run(run),
                "prUrl": result.get("pr_url") or setup.get("pr_url") or None, "status": setup.get("status"),
                "blockedReason": result.get("merge_blocked_reason") or None,
                "savedSetup": (pending.get("setup_run_id") or pending.get("setupRunId")) == run.run_id}
    journey = project_journey(company_id=context.company.pk, domain=context.organization.domain, website=website,
        capabilities=capabilities, discovery=discovery, target=target, operation=operation, epoch=epoch, proof=proof, source_runs=source_runs, ci_source_runs=ci_source_runs, permissions=grants,
        setup_pull_request=setup_pull_request, source_check=source_check, live_watch=live_watch, owner_view=owner_view)
    if config.website_connection_id:
        journey["historicalCleanup"] = cleanup_history_for_connection(config.website_connection, latest)
        journey["revision"] = evidence_digest({"current": journey["revision"], "cleanup": journey["historicalCleanup"]})
    if owner_view:
        from .website_lifecycle import project_owner
        project_owner(journey, context, config)
        if connection:
            from .website_setup_progress import attach_setup_progress
            attach_setup_progress(journey, {}, source_rows)
    from .founder_journey_cohort import is_new_journey
    if is_new_journey(context.organization, config):
        from .founder_display_copy import plain_founder_journey
        return plain_founder_journey(journey)
    return journey
