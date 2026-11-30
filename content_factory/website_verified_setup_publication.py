"""The explicit founder publication of an independently recovered setup."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from django.utils import timezone

from founder_tools.services import user_may_use_organization
from workflow_runs.models import ContentFactoryRun

from .activation import mapping
from .staff_verified_setup_recovery import CHILD, CLAIM, _snapshot, _verified
from .website_connections import authority_guard, contract_for, scoped_run_contract, setup_pr_open
from .website_contract import SHA_PATTERN, WebsiteAuthorityError
from .website_operations import validate_operation


LINEAGE = "hosted_setup_lineage_v1"
REVISION = "hosted_setup_revision_v1"
REVISION_HASHES = ("candidate_sha256", "verified_candidate_sha256", "verifier_receipt_sha256",
                   "capture_sha256", "preview_revision", "parent_visual_revision")
READY = "hosted_setup_publication_v1"
WAITING = "waiting_for_checks"
_publish_intent = ContextVar("hosted_setup_publish_intent", default=None)
READY_MUTATION = """
mutation ReadyVerifiedSetup($input: MarkPullRequestReadyForReviewInput!) {
  markPullRequestReadyForReview(input: $input) {
    clientMutationId
  }
}
"""
MERGE_STATE = """
query VerifiedSetupMergeState($id: ID!) {
  node(id: $id) {
    ... on PullRequest {
      id
      isDraft
      baseRefOid
      headRefOid
      mergeStateStatus
      reviewDecision
    }
  }
}
"""


@dataclass(frozen=True)
class ApprovedPull:
    base: str
    head: str
    number: int
    head_branch: str
    revision: str


def is_recovered(run):
    saved = mapping(getattr(run, "run_request", None))
    return CHILD in saved or LINEAGE in saved


def descendant_markers(source, child_id, fields, observation):
    """Accept a hosted edit only under #1462's exact reserved review contract."""
    if not is_recovered(source):
        return {}
    lineage = {"version": 1, "child_run_id": child_id, "source_run_id": source.run_id,
               **{key: fields[key] for key in ("operation_id", "operation_attempt", "deletion_epoch")}}
    result = mapping(observation.get("result"))
    evidence = mapping(observation.get(REVISION) or result.get(REVISION)
        or mapping(result.get("article_system_setup")).get(REVISION))
    source_candidate = fields["setup_review_candidate_v1"]
    expected = {**lineage, "source_sha": fields["expected_source_sha"],
        "parent_candidate_sha": source_candidate["candidate_sha"],
        "parent_visual_revision": source_candidate["visual_revision"],
        "parent_draft_revision": source_candidate["draft_revision"]}
    exact = (set(evidence) == expected.keys() | set(REVISION_HASHES) | {"candidate_commit_sha"}
             and all(type(evidence[key]) is type(value) and evidence[key] == value for key, value in expected.items())
             and all(isinstance(evidence.get(key), str) and len(evidence[key]) == 64
                     and all(character in "0123456789abcdef" for character in evidence[key]) for key in REVISION_HASHES)
             and isinstance(evidence.get("candidate_commit_sha"), str)
             and SHA_PATTERN.fullmatch(evidence["candidate_commit_sha"]))
    return {LINEAGE: lineage, **({REVISION: evidence} if exact else {})}


def _initial_receipt(site, run, *, observed_merge=False):
    """Recheck the original authenticated proof against this exact recovered child."""
    if not is_recovered(run) or site is None or site.state != "connected":
        return {}
    saved = scoped_run_contract(run)
    marker = mapping(saved.get(CHILD))
    if (marker.get("run_id") != run.run_id or run.organization_id != site.organization_id
            or any(type(saved.get(key)) is not type(value) or saved[key] != value
                   for key, value in contract_for(site).items())
            or saved.get("source_setup_run_id") != marker.get("original_run_id")):
        return {}
    try:
        operation = validate_operation(site, {**saved, "run_id": run.run_id})
        work = mapping(getattr(operation, "payload", None))
        if (operation is None or operation.action != "workflow" or work.get(CHILD) != marker
                or work.get("run_id") != run.run_id or work.get("workflow") != run.workflow
                or not observed_merge and work.get("configuration_revision") != site.configuration_version):
            return {}
        prepare = site.operations.filter(pk=work.get("prepare_operation_id"), action="prepare",
                                         generation=site.generation).first()
        claim = mapping(mapping(getattr(prepare, "receipt", None)).get(CLAIM))
        if (claim.get("child") != marker or claim.get("state") not in {"reserved", "queued", "review", "founder_approved"}
                or claim.get("configuration_revision") != work.get("configuration_revision")):
            return {}
        original, scope, _ = _snapshot(prepare, marker["original_run_id"])
        proof = _verified(claim.get("proof"), scope, original)
        if proof["verifier_receipt_sha256"] != marker.get("verifier_receipt_sha256"):
            return {}
        from .website_model_led_setup import ladder_for
        from .website_setup_preview import DIGEST
        result = mapping(run.result)
        setup = mapping(result.get("article_system_setup"))
        emitted = [details.get("verifier_receipt_sha256") for details in (result, setup)
                   if "verifier_receipt_sha256" in details]
        candidate = mapping(ladder_for(result).get("result_proof")).get("candidate_sha256")
        declared = [details.get("hosted_setup_verified_candidate_sha256") for details in (result, setup)
                    if "hosted_setup_verified_candidate_sha256" in details]
        # Earlier verified-recovery status omitted the explicit overlay digest.
        # That authenticated branch ledger is authoritative only for the exact
        # Backend-reserved child and original receipt checked above.
        if (setup.get("source_setup_run_id") != marker.get("original_run_id")
                or not isinstance(candidate, str) or not DIGEST.fullmatch(candidate)
                or any(digest != proof["verifier_receipt_sha256"] for digest in emitted)
                or any(digest != candidate for digest in declared)):
            return {}
        return {**proof, "verified_candidate_sha256": candidate}
    except WebsiteAuthorityError:
        return {}


def receipt(site, run, *, merged=False):
    """Trace an exact review child back through accepted edits to its hosted recovery."""
    from .reconciliation import _setup_review_dispatch
    from .website_model_led_setup import ladder_for
    from .website_setup_preview import candidate_head, has_editor_assets, retained

    observed_merge = merged and _has_merge_intent(site, run)
    visited = set()
    latest_proof = None
    while site is not None and is_recovered(run) and run.run_id not in visited:
        visited.add(run.run_id)
        saved = scoped_run_contract(run)
        if CHILD in saved:
            initial = _initial_receipt(site, run, **({"observed_merge": True} if observed_merge else {}))
            return (latest_proof or initial) if initial else {}
        marker = mapping(saved.get(LINEAGE))
        proof = mapping(saved.get(REVISION))
        try:
            operation = validate_operation(site, {**saved, "run_id": run.run_id})
        except WebsiteAuthorityError:
            return {}
        dispatch = (_setup_review_dispatch(operation, **({"observe_setup_merge": True} if observed_merge else {}))
                    if operation is not None and operation.state not in {"cancelled", "deleted"} else None)
        if dispatch is None:
            return {}
        parent, batch, child_id, fields = dispatch
        confirmed = descendant_markers(parent, child_id, fields, {REVISION: proof})
        result = mapping(run.result)
        preview = retained(result)
        parsed = mapping(ladder_for(result).get("result_proof"))
        if (child_id != run.run_id or marker != confirmed.get(LINEAGE) or proof != confirmed.get(REVISION)
                or batch.get("status") != "accepted" or batch.get("revisionRunId") != child_id
                or run.organization_id != site.organization_id
                or any(type(saved.get(key)) is not type(value) or saved[key] != value
                       for key, value in contract_for(site).items())
                or not has_editor_assets(preview) or preview.get("revision") != proof.get("preview_revision")
                or preview.get("source_sha") != proof.get("source_sha")
                or candidate_head(result) != proof.get("candidate_commit_sha")
                or parsed.get("candidate_sha256") != proof.get("verified_candidate_sha256")):
            return {}
        latest_proof = latest_proof or proof
        run = parent
    return {}


def latest_review_child(site, original):
    """Follow ready accepted edits while preserving the protected first child's identity."""
    current = original
    visited = {current.run_id}
    while True:
        batch = mapping(mapping(current.result).get("component_feedback_latest_batch"))
        successor = batch.get("revisionRunId")
        if not successor or successor in visited or batch.get("status") not in {"accepted", "completed"}:
            return current
        candidate = ContentFactoryRun.objects.filter(run_id=successor, organization_id=site.organization_id,
                                                     workflow="article_system_setup").first()
        if candidate is None:
            return current
        ancestry = mapping(mapping(candidate.run_request).get(LINEAGE))
        merged = mapping(candidate.result).get("status") == "merged"
        if (ancestry.get("source_run_id") != current.run_id
                or not receipt(site, candidate, merged=merged)):
            return current
        current = candidate
        visited.add(current.run_id)


def _has_merge_intent(site, run):
    """Allow re-verifying the observed merge after the expected source transition."""
    from .website_setup_preview import candidate_head, merge_allowed

    if not site or not merge_allowed(run):
        return False
    result = mapping(run.result)
    intent, merge = mapping(result.get("publish_merge_intent")), mapping(result.get("merge_response"))
    return bool(result.get("status") == "merged" and merge.get("merged") is True
        and SHA_PATTERN.fullmatch(str(merge.get("sha") or ""))
        and all(intent.get(key) == value for key, value in contract_for(site).items())
        and intent.get("run_id") == run.run_id
        and intent.get("operation_id") == scoped_run_contract(run).get("operation_id")
        and intent.get("source_sha") == scoped_run_contract(run).get("expected_source_sha")
        and intent.get("head_sha") == candidate_head(result))


def approved_pull(site, run, revision=None):
    """Bind the action and projected availability to the saved approved capture and PR."""
    from .vibe_marketing_views import _pull_request_number_from_run
    from .website_model_led_setup import ladder_for, reviewed_base
    from .website_setup_preview import has_editor_assets, merge_allowed, retained

    if not setup_pr_open(run) or not merge_allowed(run):
        return None
    proof = receipt(site, run)
    preview = retained(run.result)
    ladder = ladder_for(run.result)
    result = mapping(run.result)
    setup = mapping(result.get("article_system_setup"))
    head_branch = result.get("branch_name") or setup.get("branch_name")
    head = preview.get("candidate_sha")
    number = _pull_request_number_from_run(run)
    if (not proof or not has_editor_assets(preview) or (revision is not None and revision != preview.get("revision"))
            or not head_branch or head_branch == site.branch or type(number) is not int or number < 1
            or proof["verified_candidate_sha256"] != mapping(ladder.get("result_proof")).get("candidate_sha256")
            or reviewed_base(run, head, site) != proof["source_sha"]
            or preview.get("source_sha") != proof["source_sha"]):
        return None
    return ApprovedPull(proof["source_sha"], head, number, head_branch, preview["revision"])


def require_actor(site, user):
    """Only the current founder who authorised this connection can publish it."""
    if (site is None or not user or not getattr(user, "is_active", False)
            or site.authorized_by_id != user.pk or not user_may_use_organization(user, site.organization)):
        raise WebsiteAuthorityError("website_owner_review_required", "Only the website owner can publish this directory.", status=403)


def verify_pull(site, approved, pull, *, allow_merged=False):
    """Check an exact same-repository pull request against the approved preview."""
    base, head = mapping(pull.get("base")), mapping(pull.get("head"))
    pending = pull.get("state") == "open" and pull.get("merged") is False
    merged = allow_merged and pull.get("state") == "closed" and pull.get("merged") is True
    if (not (pending or merged) or type(pull.get("number")) is not int or pull["number"] != approved.number
            or pull.get("html_url") != f"https://github.com/{site.github_repo}/pull/{approved.number}"
            or head.get("sha") != approved.head or head.get("ref") != approved.head_branch
            or base.get("ref") != site.branch or (pending and base.get("sha") != approved.base)
            or any(mapping(side.get("repo")).get("id") != site.repository_id
                   or str(mapping(side.get("repo")).get("full_name", "")).casefold() != site.github_repo.casefold()
                   for side in (base, head))
            or type(pull.get("draft")) is not bool or not isinstance(pull.get("node_id"), str) or not pull["node_id"]):
        raise WebsiteAuthorityError("setup_verification_required", "The pull request changed. Review the current directory before publishing.")


def ready_receipt(approved):
    return {"base_sha": approved.base, "head_sha": approved.head, "number": approved.number,
            "head_branch": approved.head_branch, "revision": approved.revision}


def publication_state(site, run, approved):
    op = validate_operation(site, scoped_run_contract(run))
    state = mapping(mapping(getattr(op, "receipt", None)).get(READY))
    return WAITING if state.get("pull") == ready_receipt(approved) and state.get("status") == WAITING else ""


def require_current(site, run, approved, user):
    """Re-read the persisted approval under the normal website operation lock."""
    require_actor(site, user)
    current = ContentFactoryRun.objects.filter(pk=run.pk, run_id=run.run_id).first()
    if current is None or approved_pull(site, current, approved.revision) != approved:
        raise WebsiteAuthorityError("setup_verification_required", "The approved directory changed. Review it again before publishing.")


def persist_waiting(run, approved, user):
    binding = scoped_run_contract(run)
    with authority_guard(binding, action="read") as current:
        require_current(current, run, approved, user)
        operation = current.operations.select_for_update().get(pk=binding["operation_id"])
        receipt_value = {"pull": ready_receipt(approved), "status": WAITING, "actor_id": user.pk}
        previous = mapping(mapping(operation.receipt).get(READY))
        if all(previous.get(key) == value for key, value in receipt_value.items()):
            return
        operation.receipt = {**mapping(operation.receipt),
                             READY: {**receipt_value, "at": timezone.now().isoformat()}}
        operation.save(update_fields=["receipt", "updated_at"])


def github_graphql(token, query, variables):
    """Call GitHub with the existing repository-scoped credential."""
    from . import vibe_marketing_views as views

    views.require_unlocked_remote_call()
    response = views.http_client.post("https://api.github.com/graphql",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        json={"query": query, "variables": variables}, timeout=(3, 10), allow_redirects=False)
    response.raise_for_status()
    value = mapping(response.json())
    return mapping(value.get("data")) if not value.get("errors") else {}


@contextmanager
def publication_intent(run, approved, user):
    """Limit GitHub mutation to the explicit approved pull request."""
    ticket = _publish_intent.set((run, approved, user))
    try:
        yield
    finally:
        _publish_intent.reset(ticket)


def verify_provider_intent(site, method, path, binding):
    """Check the founder's exact approval inside the latest website authority lock."""
    intent = _publish_intent.get()
    if not intent:
        return False
    run, approved, user = intent
    ready = method.upper() == "POST" and path == "/graphql"
    merge = method.upper() == "PUT" and path == f"/repos/{site.github_repo}/pulls/{approved.number}/merge"
    if binding.get("run_id") != run.run_id or not (ready or merge):
        raise WebsiteAuthorityError("setup_verification_required", "This website operation cannot publish a different pull request.")
    require_current(site, run, approved, user)
    return ready


def mark_ready(site, run, approved, pull, user, token):
    """Only the explicit current approval may change this exact PR's draft state."""
    from .website_connections import authorize_backend_provider_mutation, record_backend_provider_outcome

    binding = scoped_run_contract(run)
    with authority_guard(binding, action="read") as current:
        require_current(current, run, approved, user)
        verify_pull(current, approved, pull)
    with publication_intent(run, approved, user):
        operation_id = authorize_backend_provider_mutation("POST", "/graphql")
    if not operation_id:
        raise WebsiteAuthorityError("website_operation_required", "The verified draft needs a current website operation.")
    marker = f"{run.run_id}:{approved.number}:{approved.head}"
    try:
        response = github_graphql(token, READY_MUTATION, {"input": {
            "pullRequestId": pull["node_id"], "clientMutationId": marker}})
        accepted = mapping(response.get("markPullRequestReadyForReview")).get("clientMutationId") == marker
    except (OSError, ValueError):
        accepted = False
    record_backend_provider_outcome(operation_id, accepted=accepted, payload={"number": approved.number})


def merge_method(site, repository):
    """Use a merge strategy the selected repository actually allows."""
    repository = mapping(repository)
    if (type(repository.get("id")) is not int or repository["id"] != site.repository_id
            or repository.get("default_branch") != site.branch
            or str(repository.get("full_name") or "").casefold() != site.github_repo.casefold()):
        raise WebsiteAuthorityError("setup_verification_required", "The connected repository changed before publishing.")
    method = next((name for name in ("squash", "merge", "rebase")
                   if repository.get(f"allow_{name}_merge") is True), None)
    if not method:
        raise WebsiteAuthorityError("setup_verification_required", "GitHub does not allow merging this repository from Chat.")
    return method


def protection_decision(approved, pull, *, token):
    """Check the same head against GitHub's non-bypassed mergeability signal."""
    try:
        result = github_graphql(token, MERGE_STATE, {"id": pull["node_id"]})
    except (OSError, ValueError):
        return "wait", False
    node = mapping(result.get("node"))
    if not node:
        return "wait", False
    if (node.get("id") != pull["node_id"] or node.get("isDraft") is not False
            or node.get("baseRefOid") != approved.base or node.get("headRefOid") != approved.head):
        raise WebsiteAuthorityError("setup_verification_required", "The pull request changed while its merge protection was being checked.")
    if node.get("reviewDecision") in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}:
        return "review", False
    if node.get("mergeStateStatus") in {"DIRTY", "BEHIND"}:
        return "manual", False
    if node.get("mergeStateStatus") == "CLEAN" and node.get("reviewDecision") in {None, "APPROVED"}:
        return "merge", node.get("reviewDecision") == "APPROVED"
    return "wait", False


def deployment_status(site, run):
    """A recorded setup merge remains pending until the public proof is verified."""
    from .website_model_led_setup import candidate_for, setup_registered

    if not is_recovered(run) or mapping(run.result).get("status") != "merged" or not receipt(site, run, merged=True):
        return {}
    candidate = candidate_for(run.result)
    if not candidate:
        return {}
    if not setup_registered(site, candidate):
        return {"setup_deployment_status": "awaiting_deployment"}
    return {"setup_deployment_status": "verified",
            "setup_public_url": f"https://{site.organization.domain}{candidate['route_path']}"}
