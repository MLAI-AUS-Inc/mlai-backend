"""Close a founder's exact abandoned, comment-only setup update after worker proof."""
from dataclasses import dataclass
from urllib.parse import quote
from uuid import UUID

from django.db.models import Q
from django.utils.dateparse import parse_datetime
from rest_framework.response import Response
from rest_framework.views import APIView

from founder_tools import membership
from founder_tools.services import user_may_use_organization
from integrations import http_client
from workflow_runs.models import ContentFactoryRun

from . import website_setup_preview as visual
from . import website_unapplied_feedback
from .activation import mapping
from .dispatch_models import ContentFactoryDispatchOutbox
from .models import OrganizationContentConfig, VibeMarketingComponentComment
from .run_ownership import owner_receipt
from .run_review_source import verify_review_ref
from .run_revision_child_admission import reviewed_update_child_id
from .service_capabilities import require_writable
from .website_connections import authority_guard, contract_for, scoped_run_contract, verify_repository_head
from .website_contract import WebsiteAuthorityError, connection_contract, evidence_digest
from .website_models import WebsiteConnectionOperation
from .website_operations import cancel_operation, deletion_epoch
from .website_setup_preview_views import _resolve_run


AUDIT_KEY = "abandoned_setup_update_v1"
REVISION_FIELDS = ("visual_revision", "draft_revision", "default_sha", "candidate_sha")
CLOSE_FIELDS = ("claim_attempt", "claimed_at", *REVISION_FIELDS)
PUBLIC_FIELDS = {"operationId", "batchId", "previewRevision"}


def _changed():
    return WebsiteAuthorityError("website_operation_changed", "This update or its saved preview changed. Refresh and try again.")


def _unavailable():
    return WebsiteAuthorityError("REVIEW_PROVIDER_UNAVAILABLE", "The saved update could not be verified. Try again shortly.",
                                 status=503, retryable=True)


def _uuid(value):
    try:
        return type(value) is str and str(UUID(value)) == value
    except ValueError:
        return False


def _require_owner(user, site):
    if not (user and user.is_active and site.authorized_by_id == user.pk and user_may_use_organization(user, site.organization)):
        raise WebsiteAuthorityError("website_owner_review_required", "Only the founder who connected this website can recover its update.", status=403)


def require_feedback_reviewer(user, site):
    """A connected founder or an active member of the site's shared startup may recover private feedback."""
    if user and user.is_active:
        if site.authorized_by_id == user.pk:
            _require_owner(user, site)
            return
        workspace = membership.shared_workspace(site.organization)
        if workspace is not None and membership.has_membership(user, workspace):
            return
    raise WebsiteAuthorityError("website_owner_review_required", "You need access to this startup to recover its saved feedback.", status=403)


@dataclass(frozen=True)
class Candidate:
    operation_id: str
    batch: str
    source_run_id: str
    source: dict
    draft_digest: str

    def public(self):
        return {"operationId": self.operation_id, "batchId": self.batch, "previewRevision": self.source["visual_revision"]}

    def identity(self):
        return {"original_run_id": self.source_run_id, "batch_id": self.batch,
                "child_run_id": reviewed_update_child_id(self.source_run_id, self.batch, setup=True),
                "client_request_id": "review-" + self.batch, **{key: self.source[key] for key in REVISION_FIELDS}}


def _draft_digest(run, source, *, lock):
    from .article_review_views import _review_update_comment

    query = VibeMarketingComponentComment.objects
    if lock:
        query = query.select_for_update()
    rows = list(query.filter(run=run, status__in=("submitted", "draft")).order_by("created_at", "id")[:101])
    if not rows or len(rows) > 100 or any(row.status != "draft" or row.batch_id for row in rows):
        return None
    comments = [_review_update_comment(run, row) for row in rows]
    return evidence_digest({**connection_contract(scoped_run_contract(run)), "domain": run.domain, "github_repo": run.github_repo,
        "source_run_id": run.run_id, "textEdits": [], "comments": comments, "expected_source_sha": source["default_sha"],
        "setup_review_candidate_v1": source})


def _has_local_effects(site, candidate):
    identity = candidate.identity()
    key, child = identity["client_request_id"], identity["child_run_id"]
    operation = candidate.operation_id
    return (ContentFactoryRun.objects.filter(organization_id=site.organization_id).filter(
        Q(run_id=child) | Q(run_request__operation_id=operation) | Q(run_request__first_article_goal_operation_id=operation)
        | Q(result__run_owner_execution_v1__current_scope__operation_id=operation)
        | Q(run_request__feedback_batch_id=candidate.batch) | Q(run_request__client_request_id=key)
        | Q(result__run_owner_v1__identity__dispatch_key=key)).exists()
        or ContentFactoryDispatchOutbox.objects.filter(organization_id=site.organization_id)
            .filter(Q(client_request_id=key) | Q(run_id=child) | Q(payload__operation_id=operation)).exists()
        or site.repository_mutations.filter(run_id__in=(child, "")).exists())


def _has_reservation(run):
    # An uncertain dispatch on this setup can block another attempt even if its
    # failed batch or bound website is no longer eligible for owner recovery.
    related = Q(payload__source_run_id=run.run_id, payload__review_update_operation_id__isnull=False)
    latest = mapping(mapping(run.result).get("component_feedback_latest_batch"))
    batch = latest.get("id")
    if _uuid(batch) and latest.get("sourceRunId") == run.run_id:
        # A historical reservation may retain only its original client key.
        related |= Q(payload__client_request_id="review-" + batch)
    return WebsiteConnectionOperation.objects.filter(connection__organization_id=run.organization_id,
        action="workflow", state__in=("pending", "running"), payload__workflow="article_system_setup").filter(related).exists()


def _candidate(run, site, *, lock=False):
    result = mapping(run.result)
    setup = mapping(result.get("article_system_setup"))
    latest = mapping(result.get("component_feedback_latest_batch"))
    batch = latest.get("id")
    if (run.workflow != "article_system_setup" or not visual.recoverable(run) or owner_receipt(run) is not None
            or not _uuid(batch) or latest.get("sourceRunId") != run.run_id or latest.get("status") != "failed"
            or latest.get("revisionRunId") or result.get("article_review_updates")
            or any(surface.get(key) for surface in (result, setup)
                   for key in ("pr_url", "pr_number", "draft_pr_url", "publish_merge_intent"))):
        return None
    client_key = "review-" + batch
    query = site.operations.select_for_update() if lock else site.operations
    op = query.filter(action="workflow", state="running", generation=site.generation,
                      idempotency_key=f"{site.pk}:workflow:{client_key}").first()
    if op is None:
        return None
    saved = mapping(op.payload)
    receipt = mapping(op.receipt)
    if receipt != {"status": "dispatch_reconciliation_pending", "dispatch_outcome": "unknown", "remote_outcome_unknown": True}:
        return None
    source = mapping(saved.get("setup_review_candidate_v1"))
    preview, bound = visual.visual_for(run, site.organization)
    original = scoped_run_contract(run)
    branch = result.get("branch_name") or setup.get("branch_name")
    expected = {"attempt": 1, "workflow": run.workflow, "branch": site.branch, "app_root": site.app_root,
        "installation_id": site.installation_id, "repository_id": site.repository_id, "original_connection_generation": site.generation,
        "configuration_revision": site.configuration_version, "deletion_epoch": deletion_epoch(site), "client_request_id": client_key,
        "review_update_operation_id": batch, "source_run_id": run.run_id, "expected_source_sha": original.get("expected_source_sha")}
    if (bound is None or bound.pk != site.pk or not visual.has_editor_assets(preview) or preview.get("kind") != "exact"
            or any(saved.get(k) != v for k, v in expected.items()) or saved.get("run_id")
            or not original.get("operation_id") or original["operation_id"] == str(op.pk)
            or original.get("expected_source_sha") != preview.get("source_sha")
            or source.get("default_sha") != preview.get("source_sha") or source.get("candidate_sha") != preview.get("candidate_sha")
            or source.get("visual_revision") != preview.get("revision") or not source.get("draft_revision")
            or not branch or branch == site.branch or source.get("candidate_branch") != branch):
        return None
    digest = _draft_digest(run, source, lock=lock)
    if not digest or digest != saved.get("request_digest"):
        return None
    candidate = Candidate(str(op.pk), batch, run.run_id, source, digest)
    return None if _has_local_effects(site, candidate) else candidate


def _proof(candidate, *, close=None):
    from .vibe_marketing_views import _content_factory_headers, _content_factory_remote_config
    from .website_connections import require_unlocked_remote_call

    require_unlocked_remote_call()
    config = _content_factory_remote_config()
    if not config["enabled"]:
        raise _unavailable()
    url = f"{config['base_url']}/api/runs/{quote(candidate.source_run_id, safe='')}/article-review/abandoned-update"
    options = {"params": {"batch_id": candidate.batch}, "headers": _content_factory_headers(),
               "timeout": (3, 15), "allow_redirects": False}
    if close is not None:
        require_writable()
        options["json"] = close
    try:
        reply = http_client.request("GET" if close is None else "POST", url, **options)
        if reply.status_code == 409:
            raise _changed()
        if reply.status_code != 200:
            raise _unavailable()
        try:
            proof = reply.json()
        except ValueError as exc:
            raise _unavailable() from exc
    except http_client.RequestException as exc:
        raise _unavailable() from exc
    valid_status = {"closed_no_effects"} if close is not None else {"verified_no_child", "closed_no_effects"}
    if (not isinstance(proof, dict) or proof.get("status") not in valid_status
            or any(proof.get(k) != v for k, v in candidate.identity().items())
            or type(proof.get("claim_attempt")) is not int or proof["claim_attempt"] != 1
            or type(proof.get("claimed_at")) is not str):
        raise _changed()
    try:
        claimed_at = parse_datetime(proof["claimed_at"])
    except (ValueError, OverflowError):
        claimed_at = None
    if claimed_at is None or claimed_at.tzinfo is None:
        raise _changed()
    fields = {key: proof[key] for key in CLOSE_FIELDS}
    if close is not None and fields != close:
        raise _changed()
    return fields


def _recorded(site, run, user, submitted):
    if not _uuid(submitted.get("operationId")):
        return False
    followup = site.operations.filter(generation=site.generation, action="cancel-operation",
        idempotency_key=f"{site.pk}:cancel:setup-review-recovery:{submitted['operationId']}").first()
    record = mapping(mapping(followup.payload).get(AUDIT_KEY)) if followup else {}
    return bool(record and record.get("review") == submitted and record.get("founder_id") == str(user.pk)
                and record.get("run_id") == run.run_id)


def _retire(site, run, user, candidate, proof):
    # The worker has already closed this exact intake key. Fence concurrent changes
    # using the regular organisation -> website -> operation/parent lock order.
    with authority_guard(contract_for(site), action="read") as current_site:
        _require_owner(user, current_site)
        if _recorded(current_site, run, user, candidate.public()):
            return
        config = OrganizationContentConfig.objects.get(website_connection=current_site, organization=current_site.organization)
        current_site.operations.select_for_update().get(pk=candidate.operation_id)
        parent = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        if _candidate(parent, current_site, lock=True) != candidate:
            raise _changed()
        followup = cancel_operation(config, data={**contract_for(current_site), "operation_id": candidate.operation_id,
                "operation_attempt": 1, "deletion_epoch": deletion_epoch(current_site)},
            idempotency_key="setup-review-recovery:" + candidate.operation_id)
        if (any(followup.payload[key] for key in ("cancel_run_ids", "stop_preview_run_ids", "cancelled_child_operation_ids"))
                or followup.receipt.get("remote_effects") or followup.payload.get("cancelled_operation_id") != candidate.operation_id):
            raise _changed()
        followup.payload = {**followup.payload, AUDIT_KEY: {"run_id": parent.run_id, "founder_id": str(user.pk),
            "review": candidate.public(), "draft_digest": candidate.draft_digest, **candidate.identity(), **proof}}
        followup.save(update_fields=["payload"])


class WebsiteAbandonedUpdateView(APIView):
    """Offer an owner a separate, idempotent action for verified pre-dispatch failures."""

    def get(self, request, run_id):
        return self._handle(request, run_id, submit=False)

    def post(self, request, run_id):
        return self._handle(request, run_id, submit=True)

    def _handle(self, request, run_id, *, submit):
        if submit and not isinstance(request.data, dict):
            return Response({"detail": "Select the saved update to recover."}, status=400)
        context, run, error = _resolve_run(request, run_id)
        if error is not None:
            return error
        from . import website_moved_feedback as moved
        terminal = (request.data.get("kind") in (website_unapplied_feedback.KIND, moved.KIND) if submit else
                    bool(website_unapplied_feedback.latest(run).get("revisionRunId")))
        if not submit and not terminal and not _has_reservation(run):
            return Response({"recovery": None})
        site, _ = visual.bound_site(run, context.organization)
        if site is None:
            return Response({"detail": "The selected website changed."}, status=409)
        try:
            if terminal:
                require_feedback_reviewer(request.user, site)
                if submit and request.data.get("kind") == moved.KIND:
                    return moved.handle(run, site, context, request, submit=True)
                fields = PUBLIC_FIELDS | {"kind"}
                if submit and set(request.data) - {"company_id", "companyId"} != fields:
                    raise _changed()
                data = {key: request.data[key] for key in fields} if submit else None
                # Ordinary running and successful children are not recovery offers.
                try:
                    offer = website_unapplied_feedback.recover(run, site, request.user, submitted=data)
                except WebsiteAuthorityError as exc:
                    if not submit and exc.authority_code in {"website_operation_changed", "website_source_changed"}:
                        try:
                            return moved.handle(run, site, context, request, submit=False)
                        except WebsiteAuthorityError as fallback:
                            if fallback.authority_code == "website_operation_changed":
                                return Response({"recovery": None})
                            raise
                    raise
                return Response({"recovery": offer, **({"status": "cleared"} if submit else {})})
            _require_owner(request.user, site)
            if submit:
                if set(request.data) - {"company_id", "companyId"} != PUBLIC_FIELDS:
                    raise _changed()
                submitted = {key: request.data[key] for key in PUBLIC_FIELDS}
                if _recorded(site, run, request.user, submitted):
                    return Response({"recovery": None, "status": "cleared"})
            candidate = _candidate(run, site)
            if candidate is None or (submit and candidate.public() != submitted):
                raise _changed()
            verify_repository_head(site, candidate.source["default_sha"])
            verify_review_ref(site, candidate.source["candidate_branch"], candidate.source["candidate_sha"])
            proof = _proof(candidate)
            if not submit:
                return Response({"recovery": candidate.public()})
            closed = _proof(candidate, close=proof)
            _retire(site, run, request.user, candidate, closed)
            return Response({"recovery": None, "status": "cleared"})
        except WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=503 if exc.retryable else exc.status)
