"""Founder-owned article operations shared with the MLAI MCP transport.

The MCP adapter never dispatches an HTTP view or obtains provider credentials.
Paid work uses the canonical charge, admission and durable dispatch operations.
Publication can only continue an exact draft already approved in MLAI Chat.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from contextlib import contextmanager
from urllib.parse import quote, urlencode
from uuid import UUID

from django.conf import settings
from django.core.cache import cache
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from founder_tools.services import FounderCompanyContext
from . import vibe_marketing_views as views
from .article_export import article_export
from .article_publish_approval import (
    RECEIPT_KEY, article_publish_approval_receipt, article_publish_approval_receipt_matches, article_review_identity,
    article_review_identity_is_complete,
)
from .dispatch_models import ContentFactoryDispatchOutbox
from .run_cancellation import hidden_by_draft_delete
from .run_ownership import user_stop_intent
from .website_connections import authority_guard, owner_operation_scope, scoped_run_contract
from .website_contract import WebsiteAuthorityError, connection_contract


class ArticleOperationError(APIException):
    """Preserve a canonical article refusal as structured MCP error data."""

    status_code = 409
    default_code = "article_operation_unavailable"

    def __init__(self, payload, status_code=409):
        self.status_code = status_code
        super().__init__(payload)


CLOSED_RUN_STATUSES = frozenset({"cancelled", "failed", "denied"})
CLOSED_RUN_DRAFT_DETAIL = "This article run stopped before its draft was saved. Start a new article to get a draft."


def result_payload(result):
    """Unwrap domain responses without dropping price or setup refusal details."""
    if isinstance(result, Response):
        if result.status_code >= 400:
            raise ArticleOperationError(result.data, result.status_code)
        return result.data
    if not isinstance(result, dict):
        raise ArticleOperationError({"detail": "Article service returned an invalid result."}, 502)
    return result


def context_for(user, company):
    """Require the existing founder account; never create or switch a profile."""
    profile = company.profile
    if profile.user_id != user.pk or profile.role != profile.ROLE_FOUNDER:
        raise PermissionDenied("Only the owning founder can access startup articles.")
    return FounderCompanyContext(profile=profile, company=company, organization=company.organization)


def review_url(company, run_id=None):
    """Build the private owned Articles destination without capability credentials."""
    query = {"company_id": str(company.pk)}
    path = "/my-startup/articles"
    if run_id:
        path = "/my-startup/runs/" + quote(run_id, safe="")
        query.update(articleStep="review", reviewMode="expanded")
    return settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/") + path + "?" + urlencode(query)


def _saved_article(run, run_id, *, private_only=False):
    """The article of a run whose draft is kept and changed in founder_articles. None for every run of the older path."""
    from founder_articles import agents, runs as saved_articles
    if not saved_articles.marked(run):
        return None
    shown, article = saved_articles.shown(run, someone_waits=True)
    if private_only and (run_id != run.run_id or (article is not None and not agents.is_private(article))):
        raise ArticleOperationError({"detail": "This private draft is unavailable."})
    if article is None:
        from .founder_journey import is_hidden_run
        from .run_state import ACTIVE_RUN_STATUSES
        detail = ("This article was deleted." if is_hidden_run(run)
                  else "This article is still being written." if shown.status in ACTIVE_RUN_STATUSES else CLOSED_RUN_DRAFT_DETAIL)
        raise ArticleOperationError({"detail": detail, "runStatus": shown.status})
    return article


def _saved_article_payload(company, run, article, payload):
    from founder_articles.runs import address
    return {"companyId": str(company.pk), "runId": run.run_id, **payload,
            "reviewUrl": settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/") + address(article, company.pk)}


def _draft_review_url(company, run, *, private_only):
    """Open a completed portable draft even when Chat has not loaded the startup yet."""
    if private_only and run.status == "completed":
        from .founder_draft_views import is_delivered_content_only
        from .founder_notification_outbox import draft_link
        if is_delivered_content_only(run):
            return draft_link(run.run_id, company.pk)
    return review_url(company, run.run_id)


def capabilities(user, company):
    """Return current setup, approved editorial choices and Roo prices."""
    context = context_for(user, company)
    config = views._get_config(context.organization)
    from .editorial_catalog import catalog_payload
    from .website_connections import contract_for
    website = connection_contract(contract_for(config.website_connection)) if config.website_connection else None
    if website and config.default_publish_target_id:
        website["connection_target_id"] = config.default_publish_target_id
    article_capabilities = views._article_capabilities_for_context(context, config)
    from founder_articles import agents
    from founder_articles.website import writes_on_new_path
    if writes_on_new_path(context.organization, user):
        website, article_capabilities = None, agents.abilities(article_capabilities)
    return {
        "companyId": str(company.pk),
        "articleCapabilities": article_capabilities,
        "websiteConnection": website,
        "editorialCatalog": catalog_payload(config.pillar_strategy),
        "reviewUrl": review_url(company),
    }


def _public_connection(item):
    """Operator set-up notes (environment variable names) are not for a founder's AI."""
    if item.get("configured") is False and item.get("warning"):
        item["warning"] = "This connection is not available yet."
    return item


def private_startup_readiness(user, company):
    """Return only Pulse readiness for the selected startup, without billing or repository lookups."""
    from integrations.services.external_connectors import serialize_source_status
    from community_chat.startups.lifecycle import UPDATE_PROVIDERS, HIDDEN_PULSE_PROVIDERS, source_capabilities
    # company_for has already checked Pulse access, including current shared
    # membership. Do not request the separate founder-only Articles context.
    state = serialize_source_status(user, organization=company.organization)
    connections = []
    for item in state.get("sources", []):
        provider = item.get("provider") or item.get("key")
        if provider in UPDATE_PROVIDERS and provider not in HIDDEN_PULSE_PROVIDERS:
            connections.append({"provider": provider, "usableForUpdates": source_capabilities(item)["usableForUpdates"]})
    return {"companyId": str(company.pk), "startup": {"name": company.name}, "connections": connections}


def _superseded_article_ids(context):
    """Batch the review-ready descendant check across the entire owned revision chain."""
    parents, pending = {}, []
    revisions = views.ContentFactoryRun.objects.filter(
        domain=context.organization.domain, workflow="article_revision",
    ).only("run_id", "organization_id", "workflow", "domain", "status", "approval_state", "run_request", "result")
    for child in revisions.iterator(chunk_size=20):
        if views._run_belongs_to_context(child, context):
            parents[child.run_id] = views._run_source_run_id(child)
            if views._component_revision_is_review_ready(child):
                pending.append(parents[child.run_id])
    superseded = set()
    while pending:
        source = pending.pop()
        if source and source not in superseded:
            superseded.add(source)
            pending.append(parents.get(source))
    return superseded


_PUBLICATION_FIELDS = (
    "pr_url", "pr_number", "pr_merged_at", "merge_commit_sha", "on_main_verified_at",
    "on_main_commit_sha", "live_url", "live_verified_at",
)


def _private_packages(context, runs, records):
    """Identify completed portable drafts with storage receipts but no release activity."""
    from .founder_draft_views import is_delivered_content_only, posted_record

    # Packaging a copy-ready article also writes WrittenArticle.published_at.
    # Only the exact writing run can qualify. A matching slug alone never does.
    possible = {}
    for run in runs:
        matched = records.get(run.run_id, ())
        if (len(matched) != 1 or run.status != "completed"
                or run.organization_id != context.organization.id or not is_delivered_content_only(run)):
            continue
        article = matched[0]
        if (article.publish_status != views.ArticlePublishStatus.WRITTEN
                or any(getattr(article, field) for field in _PUBLICATION_FIELDS)):
            continue
        possible[run.run_id] = run
    if not possible:
        return set()

    # A publish child can exist before its ID is reflected on the parent.
    child_ids = {views._deterministic_publish_child_run_id(source): source for source in possible}
    for child in views.ContentFactoryRun.objects.filter(run_id__in=list(child_ids)).values_list("run_id", flat=True):
        possible.pop(child_ids[child], None)
    config = views.OrganizationContentConfig.objects.filter(organization=context.organization).only("pillar_strategy").first()
    for source in list(possible):
        receipt = posted_record(config, source)
        if any(receipt.get(key) for key in ("url", "postedAt", "postedLinkOperations")):
            del possible[source]

    # Keep collisions with any *other* written article blocked, even if the
    # original dashboard window did not reach that older article.
    if possible:
        identities = views.WrittenArticle.objects.filter(organization=context.organization).only(
            "source_run_id", "title", "slug", "primary_keyword", "analytics_id")
        for article in identities.iterator(chunk_size=250):
            keys = views._written_article_identity_keys_for_article(article)
            for source, run in list(possible.items()):
                if source != article.source_run_id and views._article_draft_matches_written(run, keys):
                    del possible[source]
            if not possible:
                break
    return set(possible)


def _private_draft_runs(context, runs, written):
    """Use the same founder, lifecycle and publication checks for discovery and direct IDs.

    A run whose draft is kept in founder_articles is never one of these: its article is asked for there.
    """
    from founder_articles.runs import marked
    eligible = [run for run in runs if (
        not marked(run) and run.workflow in views.ARTICLE_WORKFLOWS and views._run_belongs_to_context(run, context)
        and run.domain == context.organization.domain
        and run.status in views._REVIEW_READY_REVISION_RUN_STATUSES
        and run.approval_state in {views.ContentFactoryApprovalState.NOT_REQUIRED, views.ContentFactoryApprovalState.APPROVAL_REQUIRED}
        and not hidden_by_draft_delete(run.status, run.result) and not user_stop_intent(run)
        and not (run.result or {}).get("article_review_approval")
        and not article_publish_approval_receipt(run)
        and not views._run_has_external_publish_evidence(run)
    )]
    if not eligible:
        return []
    records = {}
    for article in views.WrittenArticle.objects.filter(
        organization=context.organization, source_run_id__in=[run.run_id for run in eligible],
    ).only("source_run_id", "publish_status", *_PUBLICATION_FIELDS):
        records.setdefault(article.source_run_id, []).append(article)
    private = _private_packages(context, eligible, records)
    excluded = _superseded_article_ids(context)
    return [run for run in eligible if run.run_id not in excluded and (
        run.run_id in private or (
            run.run_id not in records and not views._article_draft_matches_written(run, written)
        )
    )]


def private_article_drafts(user, company, *, limit):
    """Filter private candidates before collapsing related attempts into draft cards."""
    from .bootstrap_run_lifetime import release_projection_runs
    context = context_for(user, company)
    written = views._written_article_identity_keys(context.organization)
    runs, owned = views._article_draft_run_window(context.organization, scan_limit=50)
    try:
        eligible = _private_draft_runs(context, runs, written)
        # The private filter above has already resolved written identities.
        # Dashboard rules alone would hide every completed portable package.
        cards = views._article_draft_cards(eligible, written_keys={}, limit=limit)
    finally:
        release_projection_runs(owned)
    from founder_articles import agents
    cards = _newest([*agents.listed(context.organization, limit=limit, private_only=True), *cards], limit)
    return {"companyId": str(company.pk),
            "drafts": [{key: item[key] for key in ("runId", "title", "status", "updatedAt") if key in item}
                       for item in cards], "reviewUrl": review_url(company)}


def _newest(cards, limit):
    return sorted(cards, key=lambda card: card.get("updatedAt") or "", reverse=True)[:limit]


def account(user, company):
    """Expose account-owned connection readiness, never tokens or provider data."""
    from integrations.services.external_connectors import serialize_source_status
    from community_chat.startups.lifecycle import pulse_source_visible, source_capabilities
    from community_chat.startups.website_connections import website_connection_sources
    context = context_for(user, company)
    state = serialize_source_status(user, organization=context.organization)
    sources = [source_capabilities(item) for item in state.get("sources", []) if pulse_source_visible(item)]
    sources.extend(website_connection_sources(user, company))
    allowed = ("provider", "key", "label", "name", "status", "configured", "available",
               "enabled", "usableForUpdates", "canConnect", "warning", "capability")
    return {
        "companyId": str(company.pk), "startup": {"name": company.name, "domain": context.organization.domain},
        "account": {"id": user.pk}, "rooBalancePoints": views._roo_points_balance_for_user(user),
        "connections": [_public_connection({key: item[key] for key in allowed if key in item}) for item in sources],
        **capabilities(user, company),
        "connectionsUrl": settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/") + "/my-startup/connections?" + urlencode({"company_id": str(company.pk)}),
    }


def owned_run(context, run_id, *, articles_only=False):
    """Resolve a persisted run and its domain/company binding before remote reads."""
    run = views.ContentFactoryRun.objects.prefetch_related("steps").filter(run_id=run_id).first()
    if run is None:
        run = (views.ContentFactoryRun.objects.prefetch_related("steps")
               .filter(run_request__client_request_id=run_id).order_by("-id").first())
    permitted = views.ARTICLE_WORKFLOWS if articles_only else views.ARTICLE_WORKFLOWS | views.DISCOVERY_WORKFLOWS
    if run is None or run.workflow not in permitted or not views._run_belongs_to_context(run, context):
        raise PermissionDenied("This article run is unavailable to the selected startup.")
    return run


def list_articles(user, company, *, limit=20):
    """List private drafts and article records with authoritative publishing state."""
    context = context_for(user, company)
    from founder_articles import agents
    older = {card["runId"]: card for card in views._recent_article_drafts(context.organization, limit=limit)}
    saved = [{**older.pop(item["runId"], {}), **item} for item in agents.listed(context.organization, limit=limit)]
    return {"companyId": str(company.pk),
            "drafts": _newest([*saved, *older.values()], limit),
            "articles": views._recent_written_topics(context.organization, limit=limit),
            "reviewUrl": review_url(company)}


def run_status(user, company, run_id):
    """Read worker progress without mutating a user draft or approval state."""
    context = context_for(user, company)
    try:
        run = owned_run(context, run_id)
    except PermissionDenied:
        receipt = _owned_dispatch(user, company, run_id)
        if receipt is None:
            raise
        return _dispatch_payload(receipt, company, replayed=False)
    remote = views._call_content_factory_run_status(run.run_id, workflow=run.workflow)
    if remote and not views._is_status_poll_unavailable_payload(remote):
        if str(remote.get("run_id") or remote.get("job_id") or run.run_id) != run.run_id:
            raise ArticleOperationError({"detail": "The worker returned another run."}, 502)
        with views._remote_response_write_guard(remote, workflow=run.workflow):
            pass
    else:
        remote = {}
    from founder_articles import runs as saved_articles
    shown, article = saved_articles.shown(run, someone_waits=True)
    state = {**views._serialize_run(shown, context=context, mode="status"), **saved_articles.told(shown, article)}
    topic_result = views._run_result_from_remote(remote) if remote else (run.result or {})
    # What the worker says of a run holds only until something else is shown of it.
    worker = remote if shown is run else {}
    return {"companyId": str(company.pk), "runId": run.run_id, "run": state,
            "workerStatus": {key: worker[key] for key in ("status", "current_step", "progress", "approval_state") if key in worker},
            "topicCandidates": views._extract_topic_candidates_from_result(topic_result),
            "reviewUrl": review_url(company, run.run_id)}


def _require_private_draft(context, run, run_id):
    """Refuse stale direct identifiers and internal dispatch aliases before a worker read."""
    if run_id != run.run_id or not _private_draft_runs(
            context, [run], views._written_article_identity_keys(context.organization)):
        raise ArticleOperationError({"detail": "This private draft is unavailable."})


def _draft_snapshot(run, *, private_only, latest):
    """Require the canonical current review before sharing or editing private text."""
    from .article_review_views import remote_review
    try:
        snapshot = result_payload(remote_review(run))
    except ArticleOperationError as exc:
        # A stopped run never finishes its draft, so "still being prepared" would mislead.
        if exc.status_code == 409 and run.status in CLOSED_RUN_STATUSES:
            raise ArticleOperationError({"detail": CLOSED_RUN_DRAFT_DETAIL, "runStatus": run.status}, 409) from exc
        raise
    # The canonical markdown of a portable draft can already be saved while
    # its visual preview rebuilds. Match the founder copy policy. Never infer
    # saved text from a pending command or relax the revision/run checks.
    from .founder_draft_views import copy_without_preview_enabled, is_delivered_content_only
    allow_pending = (private_only and snapshot.get("previewPending") is True
                     and copy_without_preview_enabled() and is_delivered_content_only(run))
    export = article_export(snapshot, run_id=run.run_id, latest_run_id=latest.run_id if latest else None,
                            allow_preview_pending=allow_pending)
    fields = snapshot.get("fields", [])
    if private_only:
        if (export["status"] != "ready" or snapshot.get("articleId", run.run_id) != run.run_id
                or any(snapshot.get(key) for key in ("approved", "readOnly", "readonly", "pendingUpdate", "revisionRunId"))
                or not isinstance(fields, list)):
            raise ArticleOperationError({"detail": "This private draft is unavailable."})
        fields = [field for field in fields if isinstance(field, dict) and field.get("kind") == "text"
                  and not field.get("protected") and isinstance(field.get("id"), str)
                  and isinstance(field.get("value"), str) and isinstance(field.get("label", ""), str)
                  and isinstance(field.get("required", False), bool)
                  and ("capabilities" not in field or
                       (isinstance(field["capabilities"], list) and "editText" in field["capabilities"]))]
    return snapshot, export, fields


def draft(user, company, run_id, *, private_only=False):
    """Read only the exact canonical markdown snapshot and current review fields."""
    context = context_for(user, company)
    run = owned_run(context, run_id, articles_only=True)
    article = _saved_article(run, run_id, private_only=private_only)
    if article is not None:
        from founder_articles import agents
        return _saved_article_payload(company, run, article, agents.draft(article, run.run_id))
    if private_only:
        _require_private_draft(context, run, run_id)
    latest = None if private_only else views._latest_review_ready_component_revision(run, context)
    snapshot, export, fields = _draft_snapshot(run, private_only=private_only, latest=latest)
    return {"companyId": str(company.pk), "runId": run.run_id,
            "revision": snapshot.get("revision"), "previewPending": snapshot.get("previewPending"),
            "fields": fields, "articleExport": export,
            "latestRunId": latest.run_id if latest else None,
            "reviewUrl": _draft_review_url(company, run, private_only=private_only)}


@contextmanager
def _request_lock(key):
    """Serialise a paid MCP retry before consulting the durable operation receipt."""
    name = "mlai-mcp-article-request:" + hashlib.sha256(key.encode()).hexdigest()
    token = secrets.token_urlsafe(24)
    if not cache.add(name, token, timeout=180):
        raise ArticleOperationError({"detail": "This request is in progress. Retry with the same idempotencyKey.",
                                     "code": "article_request_in_progress", "retryable": True})
    try:
        yield
    finally:
        if cache.get(name) == token:
            cache.delete(name)


def _paid_identity(user, company, key, kind):
    key = str(UUID(key))
    return "mlai-mcp-" + kind + ":" + hashlib.sha256(f"{user.pk}:{company.pk}:{key}".encode()).hexdigest()


def _owned_dispatch(user, company, request_id):
    """Read only an article dispatch reserved for this owner and startup."""
    row = ContentFactoryDispatchOutbox.objects.filter(client_request_id=request_id, organization=company.organization).first()
    request = ((row.payload or {}).get("request") or {}) if row else {}
    if row is None or request.get("roo_points_requested_by_user_id") != user.pk or not request.get("mcp_request_hash"):
        return None
    return row


def _dispatch_payload(row, company, *, replayed):
    """Expose a provisional durable start while its worker/outbox resolves delivery."""
    run_id = row.run_id or row.client_request_id
    return {"companyId": str(company.pk), "runId": run_id, "status": row.state,
            "dispatchPending": row.state in {"pending", "delivering", "awaiting_resolution", "refund_pending"},
            "replayed": replayed, "reviewUrl": review_url(company, run_id)}


def start(user, company, arguments, *, research=False, stock_images_only=False):
    """Reuse one scoped paid run, preserving quote, billing and dispatch fences."""
    from content_factory.service_capabilities import require_writable
    from founder_articles.website import writes_on_new_path
    require_writable()
    context = context_for(user, company)
    arguments = {**arguments, "companyId": str(company.pk), "idempotencyKey": str(UUID(arguments["idempotencyKey"]))}
    if not research:
        arguments["websiteConnection"] = connection_contract(arguments.get("websiteConnection"))
    request_id = _paid_identity(user, company, arguments["idempotencyKey"], "research" if research else "article")
    request_hash = hashlib.sha256(json.dumps(arguments, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    # The canonical research service additionally binds its input to payer/startup.
    stored_key = "vibe-research:" + hashlib.sha256(f"{user.pk}:{company.pk}:{request_id}".encode()).hexdigest() if research else request_id
    with _request_lock(request_id):
        existing = views.ContentFactoryRun.objects.filter(run_request__client_request_id=stored_key).order_by("-id").first()
        if existing is not None:
            if not views._run_belongs_to_context(existing, context) or (existing.run_request or {}).get("mcp_request_hash") != request_hash:
                raise ArticleOperationError({"detail": "This idempotencyKey was already used for a different article request.", "code": "article_request_conflict"})
            return {"companyId": str(company.pk), **views._run_start_payload(existing), "replayed": True,
                    "reviewUrl": review_url(company, existing.run_id)}
        dispatch = _owned_dispatch(user, company, stored_key)
        if dispatch is not None:
            if dispatch.payload["request"]["mcp_request_hash"] != request_hash:
                raise ArticleOperationError({"detail": "This idempotencyKey was already used for different article inputs.", "code": "article_request_conflict"})
            # A crash between charge and local-run persistence must reuse the
            # original durable research/article request and its input hash.
            return _dispatch_payload(dispatch, company, replayed=True)
        data = {key: value for key, value in arguments.items() if key not in {"companyId", "idempotencyKey", "websiteConnection"}}
        data["clientRequestId"] = request_id
        if research:
            data.update(customTopicTitle=data.pop("topic", ""), customTopicContext=data.pop("context", ""))
            result = views.start_article_research(user=user, context=context, data=data, request_hash=request_hash)
        elif writes_on_new_path(context.organization, user):
            if stock_images_only:
                data["image_source"] = "stock"
            result = views.start_article_generation(user=user, context=context, data=data, request_hash=request_hash)
        else:
            expected = connection_contract(arguments["websiteConnection"])
            if not expected:
                raise ValidationError("Use the reviewed websiteConnection returned by get_article_capabilities.")
            config = views._get_config(context.organization)
            if expected.get("connection_target_id") != config.default_publish_target_id:
                raise WebsiteAuthorityError("website_target_changed", "The article destination changed. Reload article capabilities.")
            payload = {**expected, "domain": context.organization.domain, "github_repo": config.github_repo}
            with authority_guard(payload, action="read"):
                pass
            data.update(expected)
            if stock_images_only:
                data["image_source"] = "stock"
            with owner_operation_scope(payload):
                result = views.start_article_generation(user=user, context=context, data=data, request_hash=request_hash, website_contract=expected)
        response = result_payload(result)
        run_id = response.get("runId") or response.get("run_id")
        extra = {"imageSource": "stock"} if stock_images_only and not research else {}
        return {"companyId": str(company.pk), **response, **extra, "replayed": False, "reviewUrl": review_url(company, run_id)}


def revise(user, company, arguments, *, private_only=False):
    """Apply deterministic exact-revision edits with canonical replay protection."""
    from content_factory.service_capabilities import require_writable
    require_writable()
    from .article_review_views import apply_article_review_update
    context = context_for(user, company)
    run = owned_run(context, arguments["runId"], articles_only=True)
    operation_id = str(UUID(arguments["idempotencyKey"]))
    article = _saved_article(run, arguments["runId"], private_only=private_only)
    if article is not None:
        from founder_articles import agents
        try:
            revision = agents.revise(article, arguments["textEdits"], key=operation_id, user=user)
        except agents.NotSaved as exc:
            raise ArticleOperationError({"detail": str(exc)}) from exc
        return _saved_article_payload(company, run, article, {
            "revision": revision, "previewPending": False, "pendingUpdate": False})
    portable_text_batch = False
    if private_only:
        _require_private_draft(context, run, arguments["runId"])
        # An accepted replay only checks the request hash and reads the result.
        # Its original revision and field values have already been replaced.
        prior = ((run.result or {}).get("article_review_updates") or {}).get(operation_id) or {}
        if prior.get("status") != "accepted":
            snapshot, export, fields = _draft_snapshot(run, private_only=True, latest=None)
            editable = {field["id"]: field["value"] for field in fields}
            if (snapshot["revision"] != arguments["expectedRevision"]
                    or any(editable.get(edit["fieldId"]) != edit["originalValue"] for edit in arguments["textEdits"])):
                raise ArticleOperationError({"detail": "Read the current editable text before saving."})
            # A verified copy-only export can outlive its visual preview.
            # Never treat a pending content change as a pending preview.
            if export.get("previewPending"):
                if (run.status != "completed" or snapshot.get("pendingUpdate") is not False
                        or snapshot.get("refreshError") or snapshot.get("pendingResourceRefresh")
                        or snapshot.get("approved") is not False or snapshot.get("articleId") != run.run_id):
                    raise ArticleOperationError({"detail": "Wait for the current draft update to finish."})
                portable_text_batch = True
    elif views._run_has_external_publish_evidence(run):
        raise ArticleOperationError({"detail": "This article has entered publication. Create a new draft revision."})
    payload = {"action": "applyUpdate", "operationId": operation_id,
               "expectedRevision": arguments["expectedRevision"], "textEdits": arguments["textEdits"], "commentIds": []}
    result = result_payload(apply_article_review_update(
        user=user, context=context, run=run, data=payload, portable_text_batch=portable_text_batch))
    if private_only:
        result = {key: result[key] for key, kind in (("revision", str), ("previewPending", bool), ("pendingUpdate", bool))
                  if isinstance(result.get(key), kind)}
    return {"companyId": str(company.pk), "runId": run.run_id, **result,
            "reviewUrl": _draft_review_url(company, run, private_only=private_only)}


def publication(user, company, run_id):
    """Describe the exact destination and persisted founder approval requirement."""
    context = context_for(user, company)
    run = owned_run(context, run_id, articles_only=True)
    article = _saved_article(run, run_id)
    if article is not None:
        from founder_articles import agents, website
        return _saved_article_payload(company, run, article, {
            "founderApproved": False, "publishing": website.progress_of(article), "instructions": agents.HOW_TO_PUBLISH})
    config = views._get_config(context.organization)
    ready = article_publish_approval_receipt_matches(run)
    latest = views._latest_review_ready_component_revision(run, context)
    original = scoped_run_contract(run)
    approved_target = original.get("connection_target_id") or original.get("publish_target_id")
    if ready and not approved_target:
        child = views._local_publish_child_for_run(run, context=context)
        if child is not None and views._run_belongs_to_context(child, context):
            child_request = child.run_request or {}
            if child_request.get("source_run_id") == run.run_id:
                approved_target = child_request.get("publish_target_id") or child_request.get("connection_target_id")
    destination_matches = bool(approved_target and approved_target == config.default_publish_target_id
                               and run.github_repo.casefold() == config.github_repo.casefold())
    return {"companyId": str(company.pk), "runId": run.run_id,
            "reviewIdentity": article_review_identity(run),
            "reviewIdentityComplete": article_review_identity_is_complete(run),
            "founderApproved": ready and latest is None and destination_matches,
            "approvedPublishTargetId": approved_target,
            "destination": {"domain": context.organization.domain, "githubRepo": config.github_repo,
                            "publishTargetId": config.default_publish_target_id},
            "websiteConnection": connection_contract(original),
            "reviewUrl": review_url(company, run.run_id),
            "instructions": "The founder must review and approve this exact hosted draft in MLAI Chat. An agent confirmation cannot grant approval."}


def publish(user, company, arguments):
    """Continue publication only under an existing exact founder approval receipt."""
    from content_factory.service_capabilities import require_writable
    require_writable()
    context = context_for(user, company)
    run = owned_run(context, arguments["runId"], articles_only=True)
    state = publication(user, company, run.run_id)
    if "publishing" in state:
        raise ArticleOperationError({"detail": state["instructions"], "code": "article_founder_review_required",
                                     "reviewUrl": state["reviewUrl"]})
    if not state["founderApproved"] or arguments["reviewIdentity"] != state["reviewIdentity"]:
        raise ArticleOperationError({"detail": "The founder must approve this exact article in MLAI Chat before publication.",
                                     "code": "article_founder_review_required", "reviewUrl": state["reviewUrl"]})
    receipt = (run.run_request or {}).get(RECEIPT_KEY) or {}
    actor = views.founder_actor_id_for_user(user) or str(user.pk)
    if receipt.get("actor_id") != actor:
        raise PermissionDenied("This article approval belongs to another founder account.")
    if arguments["destination"] != state["destination"]:
        raise ArticleOperationError({"detail": "The publication destination changed. Review it again.", "code": "article_destination_changed"})
    original = scoped_run_contract(run)
    with authority_guard(original, action="publish"):
        pass
    # This action reuses the durable approved publish handoff; it never issues approve.
    payload = {"clientRequestId": _paid_identity(user, company, arguments["idempotencyKey"], "publish"),
               "reviewedRevision": (run.result or {}).get("article_review_approval", {}).get("revision"),
               "auto_merge": False, "request_source": "mlai_mcp", **connection_contract(original)}
    with owner_operation_scope(original):
        result = views.control_article_run(user=user, context=context, run=run, action="publish-pr", data=payload)
    return {"companyId": str(company.pk), **result_payload(result), "reviewUrl": state["reviewUrl"]}
