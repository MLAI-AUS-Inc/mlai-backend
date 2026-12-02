"""Carry unresolved feedback into a revision without rewriting its history."""

from django.db.models import Q


class _ViewsProxy:
    def __getattr__(self, name):
        from content_factory import vibe_marketing_views

        return getattr(vibe_marketing_views, name)


views = _ViewsProxy()


def setup_child_workflow():
    """Recognize a historical setup row misclassified by the generic failure mirror."""
    return Q(workflow="article_system_setup") | Q(
        workflow="direct_generate", status="failed", current_step="apply_setup_review_feedback",
        run_request__workflow="article_system_setup", result__workflow="article_system_setup",
    )


def setup_batch_state(run, batch, *, snapshot=None):
    """Combine a directory update receipt with its scoped execution or a verified pre-start failure."""
    if (run.workflow != "article_system_setup" or not isinstance(batch, dict)
            or batch.get("sourceRunId") != run.run_id or not isinstance(batch.get("id"), str)
            or not batch["id"] or batch.get("status") not in {"submitted", "running"}):
        return batch
    child_id = batch.get("revisionRunId")
    if child_id:
        from .run_revision_child_admission import reviewed_update_child_id
        if child_id != reviewed_update_child_id(run.run_id, batch["id"], setup=True):
            return batch
        failed = views.ContentFactoryRun.objects.filter(
            setup_child_workflow(), organization_id=run.organization_id, run_id=child_id,
            github_repo=run.github_repo, status__in=("failed", "cancelled", "denied"),
            run_request__source_run_id=run.run_id, run_request__feedback_batch_id=batch["id"],
        ).exists()
        return {**batch, "status": "failed"} if failed else batch
    if (not isinstance(snapshot, dict) or snapshot.get("pendingUpdate") is not False
            or snapshot.get("previewPending") is not False or snapshot.get("latestRunId") or snapshot.get("revisionRunId")
            or snapshot.get("articleId") != run.run_id or not snapshot.get("revision")
            or batch["id"] in ((run.result or {}).get("article_review_updates") or {})):
        return batch
    from .website_connections import scoped_run_contract
    from .website_models import WebsiteConnectionOperation

    contract = scoped_run_contract(run)
    site, generation = contract.get("website_connection_id"), contract.get("connection_generation")
    if not site or not generation or not run.organization_id:
        return batch
    key = "review-" + batch["id"]
    failed = WebsiteConnectionOperation.objects.filter(
        idempotency_key=f"{site}:workflow:{key}", connection_id=site, connection__organization_id=run.organization_id,
        generation=generation, action="workflow", state="failed", payload__workflow="article_system_setup",
        payload__client_request_id=key, receipt__dispatch_outcome="not_received", receipt__reason_code="dispatch_child_missing",
    ).exists()
    return {**batch, "status": "failed"} if failed else batch


def inherited_feedback(run, own_comments):
    """Return source comments and their outcomes, scoped to the same company."""
    request, result = run.run_request or {}, run.result or {}
    if (run.workflow == "article_system_setup" and request.get("setup_review_candidate_v1")
            and run.status in {"completed", "awaiting_approval", "approval_required", "needs_review"}):
        batch = result.get("component_feedback_latest_batch") or {}
        source_id = request.get("source_run_id")
        batch_id = batch.get("id")
        if (not batch_id or not source_id or batch.get("sourceRunId") != source_id
                or batch.get("revisionRunId") != run.run_id or batch.get("status") != "completed"):
            return []
        outcomes = batch.get("outcomes") or []
    elif run.workflow == "article_revision" and run.status in {"completed", "awaiting_approval"}:
        source_id = request.get("source_run_id") or result.get("source_run_id")
        batch_id = request.get("feedback_batch_id") or result.get("feedback_batch_id")
        outcomes = result.get("comment_outcomes", [])
    else:
        return []
    source = views.ContentFactoryRun.objects.filter(run_id=source_id).first() if source_id else None
    if not source or (source.organization_id != run.organization_id) or (not run.organization_id and source.domain != run.domain):
        return []
    copied = {str((comment.context or {}).get("sourceCommentId")) for comment in own_comments}
    outcomes = {str(item.get("commentId")): item for item in outcomes if isinstance(item, dict)}
    waived = {str(item.get("id")) for item in result.get("article_review_approval", {}).get("waivedComments", [])}
    records = []
    for comment in views.VibeMarketingComponentComment.objects.filter(run=source).order_by("created_at", "id"):
        key = str(comment.id)
        if key in copied or (comment.status != "draft" and comment.batch_id != batch_id):
            continue
        record = views._serialize_component_comment(comment)
        outcome = outcomes.get(key, {})
        if key in waived:
            record["status"] = "waived"
        elif record["status"] not in {"resolved", "applied"}:
            record["status"] = "addressed" if outcome.get("status") == "addressed" else "draft"
        record["outcome"] = outcome.get("summary") or "This request still needs review."
        record["context"] = {**(record["context"] or {}), "sourceCommentId": key}
        records.append((comment, record))
    return records


def materialize_feedback(run, own_comments, comment_id=None):
    """Copy an unresolved request only when it is edited or submitted again."""
    created = []
    for original, record in inherited_feedback(run, own_comments):
        if record["status"] != "draft" or (comment_id is not None and str(original.id) != str(comment_id)):
            continue
        context = dict(record["context"])
        context.pop("operationId", None)
        created.append(views.VibeMarketingComponentComment.objects.create(
            run=run, actor=original.actor, body=original.body,
            component_id=original.component_id, component_type=original.component_type,
            component_label=original.component_label, source_section_id=original.source_section_id,
            selector=original.selector, anchor=original.anchor, context=context,
        ))
    return created


def accept_addressed_feedback(run, source, batch_id):
    """Accept only confirmed outcomes; never learn from an unresolved request."""
    outcomes = (run.result or {}).get("comment_outcomes")
    comments = views.VibeMarketingComponentComment.objects.filter(run=source, batch_id=batch_id)
    # Legacy revisions had no per-comment report and keep their existing behavior.
    addressed = None if outcomes is None else [str(item.get("commentId")) for item in outcomes if item.get("status") == "addressed"]
    promoted, archived = 0, 0
    if addressed is None or set(addressed) == {str(key) for key in comments.values_list("id", flat=True)}:
        promoted, archived = views._promote_editorial_feedback_batch(run=source, batch_id=batch_id, revision_run_id=run.run_id)
    if addressed is not None:
        comments = comments.filter(id__in=addressed)
    comments.update(status=views.VibeMarketingComponentCommentStatus.APPLIED, updated_at=views.timezone.now())
    return promoted, archived
