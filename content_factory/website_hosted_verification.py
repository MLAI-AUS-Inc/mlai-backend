"""Reserve and reconcile an authenticated CF proof of the exact merged source."""
from django.conf import settings
from django.utils import timezone
from . import website_goal as goals
from . import website_verifier_recovery as recovery
from .website_contract import WebsiteAuthorityError
from .website_connections import contract_for, authority_guard, require_unlocked_remote_call

OWNED_OBSERVATION_KEY = 'hosted_verification_observation_v1'


def _requester_principal(op, context):
    """Retain the actual current requester, never the billing or site owner."""
    from django.contrib.auth import get_user_model
    from core.actor_ids import preferred_actor_id_for_user
    from .run_ownership import RunOwnershipConflict, user_principal
    requester = op.payload.get('requested_by_user_id')
    profile = getattr(context, 'profile', None)
    if (type(requester) is bool or not requester
            or str(getattr(profile, 'user_id', '')) != str(requester)):
        raise RunOwnershipConflict('The original verification requester changed.')
    user = profile.user
    if not get_user_model().objects.filter(pk=user.pk, is_active=True).exists():
        raise RunOwnershipConflict('The original verification requester is unavailable.')
    return user_principal(user.pk, preferred_actor_id_for_user(user))


def enabled(connection):
    """Hosted attestation requires the independent rollout and goal enrollment."""
    return getattr(settings,"ARTICLES_HOSTED_ATTESTATION_ENABLED",False) and getattr(settings,"ARTICLES_HOSTED_VERIFICATION_ENABLED",False) and goals.enrolled(connection.organization_id)


def remote_request(method,path,*,data=None):
    """Only fixed routes on the configured authenticated CF service are fetched."""
    from integrations import http_client
    from .vibe_marketing_views import _content_factory_remote_config,_content_factory_headers
    remote=_content_factory_remote_config()
    if not remote["enabled"]:raise WebsiteAuthorityError("worker_unavailable","Hosted verification is temporarily unavailable.",retryable=True)
    require_unlocked_remote_call()
    try:
        response=getattr(http_client,method)(remote["base_url"]+path,headers=_content_factory_headers(),**({"json":data} if data is not None else {}),timeout=(3,20))
        response.raise_for_status()
        value=response.json()
        if not isinstance(value,dict):raise ValueError("Invalid service outcome")
        return value
    except (http_client.RequestException,ValueError) as exc:
        raise WebsiteAuthorityError("worker_unavailable","Hosted native verification could not respond. It will retry.",retryable=True) from exc


def request_for(op,context,config,target,source):
    """Use original setup lineage and server target identity, never owner-supplied commands."""
    from .website_operations import reserve_workflow_operation
    from .run_ownership import R3_BACKEND_REQUEST_KEYS, WIRE_REQUEST_KEY, RunOwnershipConflict, admission_enabled
    from workflow_runs.models import ContentFactoryRun
    if admission_enabled():
        try:
            _requester_principal(op, context)
        except RunOwnershipConflict:
            raise WebsiteAuthorityError('operation_key_conflict', 'The original verification requester changed.') from None
    connection=config.website_connection
    source_run=goals.mapping(op.receipt).get("setup_run_id")
    from . import website_sealed_workflow as sealed
    candidate = snapshot = None
    if sealed.required(connection, target):
        candidate, snapshot = sealed.prepare_candidate(op, context, config, target, source)
        source_run = snapshot["source_run_id"]
    if not source_run:raise WebsiteAuthorityError("verified_target_required","The original setup verifier inputs are not yet available.",retryable=True)
    payload={**contract_for(connection),"domain":context.organization.domain,"github_repo":connection.github_repo,
        "branch":connection.branch,"expected_source_sha":source,"source_run_id":source_run,
        "target_id":target.target_key,"contract_digest":target.contract.get("contract_digest"),
        "client_request_id":f"goal:{op.pk}:hosted:{source}:{op.payload.get('attempt',1)}:{op.payload.get('retry_epoch','initial')}"}
    if candidate is not None:
        payload["publishing_inputs_digest"] = candidate["digest"]
    retry = recovery.dispatch_retry(op, payload)
    if retry is not None:
        payload["client_request_id"] += f":retry:{retry.parent_run_id}"
        if retry.resource_class:
            payload["verifier_resource_class"] = retry.resource_class
    if candidate is not None:
        # Bound identity length while preserving every original request input.
        payload["client_request_id"] = "hosted-v3:" + sealed.digest({"request": payload, "snapshot": snapshot})
    from .website_goal_budget import enabled as budget_enabled
    if budget_enabled():
        goal=op.receipt["goal"];used=goals.mapping(goal.get("budget_used"))
        payload["goal_budget"]={"version":1,"goal_id":goal["goal_id"],"scope_digest":goals.digest(goal["scope"]),
            "remaining_active_seconds":settings.ARTICLES_GOAL_ACTIVE_SECONDS-(used.get("active_seconds") or 0),
            "remaining_model_usd":settings.ARTICLES_GOAL_MODEL_USD-(used.get("model_cost") or 0)}
    if candidate is not None:
        with authority_guard(snapshot["parent_binding"], action="read") as current:
            target.refresh_from_db()
            sealed.fence_pending(current, target, {"candidate": candidate, "snapshot": snapshot})
            existing = current.operations.filter(idempotency_key=f"{connection.pk}:workflow:{payload['client_request_id']}").first()
            if existing is not None and existing.payload.get("remote_request"):
                original = existing.payload["remote_request"]
                expected = {key: value for key, value in payload.items() if key != "goal_budget"}
                actual = {key: value for key, value in original.items() if key not in {"goal_budget", "run_id", "operation_id", "operation_attempt", "deletion_epoch", *R3_BACKEND_REQUEST_KEYS}}
                if (actual != expected or existing.payload.get("sealed_inputs") != {"candidate": candidate, "snapshot": snapshot}
                        or existing.generation != current.generation or existing.state in {"cancelled", "denied", "deleted"}
                        or existing.payload.get("workflow") != "hosted_native_verification"):
                    raise WebsiteAuthorityError("operation_key_conflict", "The saved execution request changed.")
                # A later budget projection must not change the reserved child
                # identity or relaunch work after a lost provider response.
                child, payload = existing, dict(original)
            else:
                child=reserve_workflow_operation(connection,workflow="hosted_native_verification",payload=payload)
    else:
        child=reserve_workflow_operation(connection,workflow="hosted_native_verification",payload=payload)
    payload["run_id"]=str(child.pk)
    with authority_guard(payload,action="read") as current:
        child.refresh_from_db()
        saved_request = goals.mapping(child.payload.get('remote_request'))
        if WIRE_REQUEST_KEY in saved_request:
            excluded = {'goal_budget', *R3_BACKEND_REQUEST_KEYS}
            if goals.digest({key: value for key, value in payload.items() if key not in excluded}) != goals.digest(
                    {key: value for key, value in saved_request.items() if key not in excluded}):
                raise WebsiteAuthorityError('operation_key_conflict', 'The original verification request changed.')
            payload = dict(saved_request)
        binding = dict(payload)
        if candidate is not None:
            target.refresh_from_db()
            sealed.fence_pending(current, target, {"candidate": candidate, "snapshot": snapshot})
            verification = candidate["payload"]["verification"]
            binding.update(baseline_source_sha=verification["baseline_policy"]["source_sha"],
                verifier_sha256=verification["verifier"]["runner_sha256"])
            pending = {"candidate": candidate, "snapshot": snapshot}
            if child.payload.get("sealed_inputs", pending) != pending:
                raise WebsiteAuthorityError("website_configuration_changed", "The original execution proposal changed.")
            child.payload = {**child.payload, "sealed_inputs": pending, "remote_request": dict(payload)}
        child.payload={**child.payload,"run_id":payload["run_id"],"source_run_id":source_run,"binding":binding}
        child.save(update_fields=["payload","updated_at"])
        run,created=ContentFactoryRun.objects.get_or_create(run_id=payload["run_id"],defaults={"organization":context.organization,
            "domain":context.organization.domain,"github_repo":connection.github_repo,"workflow":"hosted_native_verification","status":"queued","run_request":dict(payload)})
        from .run_ownership import owner_receipt, reserve_admitted_run, seal_new_run_admission
        try:
            if run.organization_id != context.organization.pk:
                raise RunOwnershipConflict('The named verifier belongs to another startup.')
            if (created and admission_enabled()) or owner_receipt(run) is not None:
                principal = _requester_principal(op, context)
                if created:
                    seal_new_run_admission(run, created=created, principal=principal)
                else:
                    reserve_admitted_run(organization=context.organization, principal=principal,
                        workflow='hosted_native_verification', payload=payload, reserved_run_id=run.run_id)
            if owner_receipt(run) is not None:
                payload = dict(run.run_request)
                child.payload = {**child.payload, 'remote_request': dict(payload)}
                child.save(update_fields=['payload', 'updated_at'])
        except RunOwnershipConflict:
            raise WebsiteAuthorityError('operation_key_conflict', 'The saved verification admission changed.') from None
    goal=op.receipt["goal"]
    op.receipt["hosted_verification_run_id"]=run.run_id
    from .website_goal_runner import retain_child_references
    op.receipt["goal"]=retain_child_references(goal,op.receipt)
    return child,payload


def advance(op,context,config,target,source):
    """Bounded reconciliation; lost POST/worker/callback is recovered by the saved job."""
    from . import website_sealed_workflow as sealed
    if config is not None and sealed.required(config.website_connection, target):
        from .website_verification import current_ci_attestation, record_ci_attestation
        proof = current_ci_attestation(config.website_connection, target)
        if proof and proof.get("source_sha") == source:
            child = config.website_connection.operations.filter(pk=proof["operation_id"], generation=config.website_connection.generation).first()
            saved = goals.mapping(child.payload.get("binding")) if child else {}
            from .website_sealed_verification import PROOF_FIELDS
            receipt = record_ci_attestation({**{key: proof[key] for key in PROOF_FIELDS},
                "run_id": saved.get("run_id"), "source_run_id": saved.get("source_run_id")}, origin="authenticated_hosted")
            recovery.clear_diagnostic(op)
            return {"status": "completed", "operation_id": str(receipt.pk)}
    child,payload=request_for(op,context,config,target,source)
    if "publishing_inputs_digest" in payload:
        from .website_sealed_candidate import authenticated_request
        outcome=authenticated_request("post","/api/runs/hosted-native-verification",data=payload)
    else:
        outcome=remote_request("post","/api/runs/hosted-native-verification",data=payload)
    from workflow_runs.models import ContentFactoryRun
    state=outcome.get("status")
    if (outcome.get("run_id") != payload["run_id"] or not isinstance(state, str)
            or state not in {"pending","queued","running","completed","failed","cancelled","denied"}):
        raise WebsiteAuthorityError("worker_unavailable","Hosted verification has no valid saved status yet.",retryable=True)
    failure = recovery.validated_failure(outcome, payload)
    with authority_guard(payload,action="read"):
        child.refresh_from_db()
        if child.state in {"cancelled","denied","deleted"}:raise WebsiteAuthorityError("website_operation_cancelled","The hosted verifier was cancelled.")
        if child.state in {"completed", "failed"} and child.state != state:
            raise WebsiteAuthorityError("worker_unavailable", "Waiting for the verifier's saved terminal result.", retryable=True)
        previous_failure = child.receipt.get("verification_failure")
        if previous_failure is not None and previous_failure != failure:
            raise WebsiteAuthorityError("worker_unavailable", "Waiting for the verifier's saved failure evidence.", retryable=True)
        child.receipt={**child.receipt,"status":state,"repository_modified":False}
        if failure:
            child.receipt["verification_failure"] = failure
        child.state=state if state in {"completed","failed","cancelled","denied"} else "running"
        child.save(update_fields=["state","receipt","updated_at"])
        observed = {"verification":outcome.get("verification"),"usage":outcome.get("usage"),
            "generation":outcome.get("generation"),"state_version":outcome.get("state_version")}
        if failure:
            observed["verification_failure"] = failure
        from .run_ownership import (R3_BACKEND_RESULT_KEYS, RunOwnershipConflict, WIRE_REQUEST_KEY,
                                   require_admission_identity, require_event_execution)
        runs = ContentFactoryRun.objects.filter(run_id=payload["run_id"],organization=context.organization)
        if WIRE_REQUEST_KEY in payload:
            run = runs.select_for_update().get()
            try:
                receipt = require_admission_identity(run, payload)
                require_event_execution(run, payload, current=True)
            except RunOwnershipConflict:
                raise WebsiteAuthorityError('operation_key_conflict', 'The saved verification admission changed.') from None
            if receipt['authority'].get('event_protocol') == 1:
                from .website_contract import sanitized_evidence
                def count(value):
                    return value if type(value) is int and 0 <= value <= 10**12 else None
                observation = {'schema_version': 1, 'status': state,
                    **{key: count(outcome.get(key)) for key in ('generation', 'state_version')},
                    **{key+'_digest': goals.digest(sanitized_evidence(outcome[key])) if isinstance(outcome.get(key), dict) else None
                       for key in ('verification', 'usage')}}
                if failure:
                    observation["verification_failure_digest"] = goals.digest(failure)
                runs.update(result={**goals.mapping(run.result), OWNED_OBSERVATION_KEY: observation})
            else:
                runs.update(status=state, result={**observed,
                    **{key: value for key, value in goals.mapping(run.result).items() if key in R3_BACKEND_RESULT_KEYS}},
                    updated_at=timezone.now())
        else:
            runs.update(status=state, result=observed, updated_at=timezone.now())
    if state == "failed":
        if failure:
            pending = recovery.receive_failure(op, payload, failure)
            if pending:
                return pending
        raise WebsiteAuthorityError("NATIVE_VERIFICATION_FAILED", "The hosted build or article render needs repair.")
    if state in {"cancelled","denied"}:raise WebsiteAuthorityError("website_operation_cancelled","Hosted verification was cancelled.")
    if state!="completed":return {"status":"pending"}
    proof=goals.mapping(outcome.get("verification"))
    from .website_verification import record_ci_attestation
    receipt=record_ci_attestation({**proof,"run_id":payload["run_id"],"source_run_id":payload["source_run_id"]},origin="authenticated_hosted")
    recovery.clear_diagnostic(op)
    return {"status":"completed","operation_id":str(receipt.pk)}


def read_completed_proof(connection,data):
    """Authenticate original service output; caller JSON cannot select its proof origin."""
    from .website_operations import validate_operation
    if type(data.get("schema_version")) is int and data["schema_version"] == 3:
        from .website_sealed_workflow import child_inputs, validate_child_proof
        from .website_sealed_candidate import authenticated_request
        _, binding, _ = child_inputs(connection, data)
        result = authenticated_request("get", f"/api/runs/{binding['run_id']}/hosted-native-verification")
        if result.get("status") != "completed" or result.get("run_id") != binding["run_id"]:
            raise WebsiteAuthorityError("ci_attestation_required", "The executing verifier has not completed this source.")
        return validate_child_proof(connection, data, result.get("verification"))
    origin=validate_operation(connection,data)
    binding=goals.mapping(origin.payload.get("binding")) if origin else {}
    if (not origin or origin.payload.get("workflow")!="hosted_native_verification" or origin.state!="completed"
        or any(binding.get(key)!=data.get(key) for key in ("target_id","contract_digest","run_id","source_run_id"))
        or binding.get("expected_source_sha")!=data.get("source_sha")):
        raise WebsiteAuthorityError("ci_attestation_scope_mismatch","Hosted evidence differs from its original verification operation.")
    result=remote_request("get",f"/api/runs/{binding['run_id']}/hosted-native-verification")
    if result.get("status")!="completed" or result.get("run_id")!=binding["run_id"]:
        raise WebsiteAuthorityError("ci_attestation_required","The hosted verifier has not completed this source yet.")
    proof = goals.mapping(result.get("verification"))
    fields = {"schema_version", "repository_id", "github_repo", "source_sha", "website_connection_id", "connection_generation", "operation_id", "operation_attempt", "deletion_epoch", "target_id", "adapter_id", "adapter_version", "contract_digest", "source_tree_sha", "environment_fingerprint", "lockfile_digests", "artifact_digest", "baseline_build", "patched_build", "verified_routes", "content_loading", "listing", "detail", "unknown_slug_404", "canonical", "assets", "browser", "narrow_layout", "wide_layout", "evidence_digest"}
    if (set(proof) != fields or type(proof.get("schema_version")) is not int or proof["schema_version"] != 2
        or any(type(proof.get(key)) is not int or proof[key] < minimum for key, minimum in (("repository_id",1),("connection_generation",1),("operation_attempt",1),("deletion_epoch",0),("adapter_version",1)))
        or not isinstance(proof.get("source_tree_sha"), str) or not goals.SHA.fullmatch(proof["source_tree_sha"])
        or any(not isinstance(proof.get(key), str) or not goals.DIGEST.fullmatch(proof[key]) for key in ("environment_fingerprint", "artifact_digest", "contract_digest", "evidence_digest"))
        or not isinstance(proof.get("lockfile_digests"), dict) or len(proof["lockfile_digests"]) > 20
        or any(not isinstance(value, str) or not goals.DIGEST.fullmatch(value) for value in proof["lockfile_digests"].values())):
        raise WebsiteAuthorityError("ci_attestation_incomplete", "Hosted native proof has incomplete source, environment or artifact evidence.")
    return proof
