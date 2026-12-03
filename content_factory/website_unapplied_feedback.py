"""Restore submitted directory comments after a proved pre-write child failure."""
from urllib.parse import quote

from django.utils import timezone

from integrations import http_client
from workflow_runs.models import ContentFactoryRun

from . import website_setup_preview as visual
from .activation import mapping
from .article_review_feedback import setup_child_workflow
from .models import VibeMarketingComponentComment
from .run_review_source import verify_review_ref
from .run_revision_child_admission import reviewed_update_child_id
from .service_capabilities import require_writable
from .website_connections import authority_guard, contract_for, scoped_run_contract, verify_repository_head
from .website_contract import connection_contract
from .website_operations import deletion_epoch

KIND = "feedback_not_applied"
HISTORY = "unapplied_setup_feedback_recoveries"


def latest(run):
    return mapping(mapping(getattr(run, "result", None)).get("component_feedback_latest_batch"))


def _candidate(run, site, *, lock=False, historical=False):
    from .website_abandoned_update import _changed, _uuid

    saved = latest(run)
    batch, child_id = saved.get("id"), saved.get("revisionRunId")
    if (run.workflow != "article_system_setup" or not visual.recoverable(run)
            or not _uuid(batch) or saved.get("sourceRunId") != run.run_id
            or child_id != reviewed_update_child_id(run.run_id, batch, setup=True)
            or saved.get("status") not in {"submitted", "running", "failed"}):
        raise _changed()
    preview, bound = visual.visual_for(run, site.organization)
    if bound is None or bound.pk != site.pk or preview.get("kind") != "exact" or not visual.has_editor_assets(preview):
        raise _changed()
    operations = site.operations.select_for_update() if lock else site.operations
    operation = operations.filter(action="workflow", generation=site.generation,
        idempotency_key=f"{site.pk}:workflow:review-{batch}", state__in=("running", "failed")).first()
    if operation is None or site.repository_mutations.filter(run_id=child_id).exists():
        raise _changed()
    children = ContentFactoryRun.objects.select_for_update() if lock else ContentFactoryRun.objects
    child = children.filter(setup_child_workflow(), run_id=child_id, organization_id=run.organization_id,
        github_repo=run.github_repo, status="failed", current_step="apply_setup_review_feedback").first()
    if child is None:
        raise _changed()
    request = scoped_run_contract(child)
    source = mapping(request.get("setup_review_candidate_v1"))
    branch = mapping(run.result).get("branch_name") or mapping(mapping(run.result).get("article_system_setup")).get("branch_name")
    revision = request.get("configuration_revision")
    valid_revision = revision == site.configuration_version
    if historical:
        scope = {"branch": site.branch, "app_root": site.app_root, "installation_id": site.installation_id,
                 "repository_id": site.repository_id, "deletion_epoch": deletion_epoch(site),
                 "configuration_revision": revision, "original_connection_generation": site.generation}
        valid_revision = (type(revision) is int and 0 < revision <= site.configuration_version
                          and all(operation.payload.get(key) == value for key, value in scope.items()))
    if (not branch or branch == site.branch
            or operation.payload.get("workflow") != run.workflow
            or operation.payload.get("setup_review_candidate_v1") != source
            or operation.payload.get("run_id") not in (None, "", child_id)
            or connection_contract(request) != connection_contract(contract_for(site))
            or str(request.get("operation_id")) != str(operation.pk)
            or request.get("operation_attempt") != operation.payload.get("attempt")
            or request.get("deletion_epoch") != deletion_epoch(site)
            or not valid_revision
            or request.get("source_run_id") != run.run_id or request.get("feedback_batch_id") != batch
            or request.get("client_request_id") != "review-" + batch
            or source != {"visual_revision": preview.get("revision"), "draft_revision": source.get("draft_revision"),
                          "default_sha": preview.get("source_sha"), "candidate_sha": preview.get("candidate_sha"),
                          "candidate_branch": branch}
            or not all(source.values())):
        raise _changed()
    public = {"operationId": str(operation.pk), "batchId": batch, "previewRevision": source["visual_revision"], "kind": KIND}
    identity = {"kind": KIND, "operation_id": str(operation.pk), "batch_id": batch, "child_run_id": child_id,
                "original_run_id": run.run_id, **{key: value for key, value in source.items() if key != "candidate_branch"}}
    return public, identity, source, operation


def _proof(identity, *, close=None):
    from .vibe_marketing_views import _content_factory_headers, _content_factory_remote_config
    from .website_abandoned_update import _changed, _unavailable, _uuid
    from .website_connections import require_unlocked_remote_call

    require_unlocked_remote_call()
    config = _content_factory_remote_config()
    if not config["enabled"]:
        raise _unavailable()
    url = f"{config['base_url']}/api/runs/{quote(identity['original_run_id'], safe='')}/article-review/no-edits-update"
    options = {"params": {"batch_id": identity["batch_id"]}, "headers": _content_factory_headers(),
               "timeout": (3, 15), "allow_redirects": False}
    if close is not None:
        require_writable()
        options["json"] = close
    try:
        response = http_client.request("GET" if close is None else "POST", url, **options)
        if response.status_code == 409:
            raise _changed()
        if response.status_code != 200:
            raise _unavailable()
        try:
            proof = response.json()
        except ValueError as exc:
            raise _unavailable() from exc
    except http_client.RequestException as exc:
        raise _unavailable() from exc
    allowed = {"closed_no_edits"} if close is not None else {"verified_no_edits", "closed_no_edits"}
    if (not isinstance(proof, dict) or proof.get("status") not in allowed
            or any(proof.get(key) != value for key, value in identity.items())):
        raise _changed()
    outcomes = proof.get("outcomes")
    if (not isinstance(outcomes, list) or not 0 < len(outcomes) <= 100
            or any(not isinstance(item, dict) or not _uuid(item.get("commentId"))
                   or item.get("status") != "unaddressed" or not isinstance(item.get("summary"), str)
                   for item in outcomes)
            or len({item["commentId"] for item in outcomes}) != len(outcomes)):
        raise _changed()
    evidence = {**identity, "outcomes": outcomes}
    if close is not None and evidence != close:
        raise _changed()
    return evidence


def _restorable_comments(run, proof, *, lock=False):
    from .website_abandoned_update import _changed

    batch = proof["batch_id"]
    outcomes = {item["commentId"]: item for item in proof["outcomes"]}
    comments = VibeMarketingComponentComment.objects
    if lock:
        comments = comments.select_for_update()
    rows = list(comments.filter(run=run, batch_id=batch))
    if {str(comment.pk) for comment in rows} != outcomes.keys() or any(row.status != "submitted" for row in rows):
        raise _changed()
    return rows, outcomes


def _recorded(run, user, submitted):
    record = mapping(mapping(mapping(run.result).get(HISTORY)).get(submitted.get("batchId")))
    return record.get("offer") == submitted and record.get("founder_id") == str(user.pk)


def recover(run, site, user, *, submitted=None):
    """Return the specific recovery offer, or release the child and restore its drafts."""
    from .website_abandoned_update import _changed, require_feedback_reviewer

    if submitted is not None and _recorded(run, user, submitted):
        return None
    public, identity, source, _ = _candidate(run, site)
    if submitted is not None and public != submitted:
        raise _changed()
    verify_repository_head(site, source["default_sha"])
    verify_review_ref(site, source["candidate_branch"], source["candidate_sha"])
    proof = _proof(identity)
    _restorable_comments(run, proof)
    if submitted is None:
        return public
    closed = _proof(identity, close=proof)
    with authority_guard({**contract_for(site), "configuration_revision": site.configuration_version},
                         action="read") as current:
        require_feedback_reviewer(user, current)
        parent = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        if _recorded(parent, user, submitted):
            return None
        offer, checked, _, operation = _candidate(parent, current, lock=True)
        if checked != identity or offer != submitted:
            raise _changed()
        comments, outcomes = _restorable_comments(parent, closed, lock=True)
        for comment in comments:
            comment.status = "draft"
            comment.batch_id = ""
            comment.context = {**mapping(comment.context), "reviewOutcome": outcomes[str(comment.pk)]}
            comment.save(update_fields=["status", "batch_id", "context", "updated_at"])
        if operation.state == "running":
            operation.state = "failed"
            operation.next_attempt_at = None
            operation.receipt = {**mapping(operation.receipt), "status": "failed"}
            operation.save(update_fields=["state", "next_attempt_at", "receipt", "updated_at"])
        result = dict(parent.result or {})
        history = dict(mapping(result.get(HISTORY)))
        history[proof["batch_id"]] = {"offer": offer, "founder_id": str(user.pk),
                                      "child_id": proof["child_run_id"], "recovered_at": timezone.now().isoformat(),
                                      "outcomes": proof["outcomes"]}
        result[HISTORY] = history
        result["component_feedback_latest_batch"] = {
            **latest(parent), "status": "failed", "revisionRunId": None, "outcomes": proof["outcomes"]}
        ContentFactoryRun.objects.filter(pk=parent.pk).update(result=result)
    return None
