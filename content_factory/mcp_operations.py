"""Founder-owned article operations shared with the MLAI MCP transport.

The MCP adapter never dispatches an HTTP view or obtains provider credentials.
Paid work uses the canonical charge, admission and durable dispatch operations.
Publishing stays one press of the founder in MLAI Chat.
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
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.response import Response

from founder_tools.services import FounderCompanyContext
from . import vibe_marketing_views as views
from .dispatch_models import ContentFactoryDispatchOutbox


class ArticleOperationError(APIException):
    """Preserve a canonical article refusal as structured MCP error data."""

    status_code = 409
    default_code = "article_operation_unavailable"

    def __init__(self, payload, status_code=409):
        self.status_code = status_code
        super().__init__(payload)


NO_DRAFT_DETAIL = "There is no draft of this article in MLAI Chat."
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
    return settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/") + path + "?" + urlencode(query)


def _saved_article(run, run_id, *, private_only=False):
    """The article that a run wrote, as MLAI Chat keeps it."""
    from founder_articles import agents, runs as saved_articles
    if not saved_articles.marked(run):
        raise ArticleOperationError({"detail": NO_DRAFT_DETAIL})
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


def capabilities(user, company):
    """Return what can be written now, the approved editorial choices and Roo prices."""
    context = context_for(user, company)
    config = views._get_config(context.organization)
    from .editorial_catalog import catalog_payload
    from founder_articles import agents
    return {
        "companyId": str(company.pk),
        "articleCapabilities": agents.abilities(views._article_capabilities_for_context(context, config)),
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


def private_article_drafts(user, company, *, limit):
    """The drafts that nobody has published yet."""
    from founder_articles import agents
    context = context_for(user, company)
    return {"companyId": str(company.pk),
            "drafts": [{key: item[key] for key in ("runId", "title", "status", "updatedAt")}
                       for item in agents.listed(context.organization, limit=limit, private_only=True)],
            "reviewUrl": review_url(company)}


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
    """List drafts, also ones that are still being written, and article records with where each stands on the website."""
    context = context_for(user, company)
    from founder_articles import agents
    cards = {card["runId"]: card for card in views._recent_article_drafts(context.organization, limit=limit)}
    saved = [{**cards.pop(item["runId"], {}), **item} for item in agents.listed(context.organization, limit=limit)]
    return {"companyId": str(company.pk),
            "drafts": sorted([*saved, *cards.values()], key=lambda card: card.get("updatedAt") or "", reverse=True)[:limit],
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


def draft(user, company, run_id, *, private_only=False):
    """Read the whole article as Markdown, and every text of it that can be changed."""
    from founder_articles import agents
    run = owned_run(context_for(user, company), run_id, articles_only=True)
    article = _saved_article(run, run_id, private_only=private_only)
    return _saved_article_payload(company, run, article, agents.draft(article, run.run_id))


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
    require_writable()
    context = context_for(user, company)
    arguments = {**arguments, "companyId": str(company.pk), "idempotencyKey": str(UUID(arguments["idempotencyKey"]))}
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
        data = {key: value for key, value in arguments.items() if key not in {"companyId", "idempotencyKey"}}
        data["clientRequestId"] = request_id
        if research:
            data.update(customTopicTitle=data.pop("topic", ""), customTopicContext=data.pop("context", ""))
            result = views.start_article_research(user=user, context=context, data=data, request_hash=request_hash)
        else:
            if stock_images_only:
                data["image_source"] = "stock"
            result = views.start_article_generation(user=user, context=context, data=data, request_hash=request_hash)
        response = result_payload(result)
        run_id = response.get("runId") or response.get("run_id")
        extra = {"imageSource": "stock"} if stock_images_only and not research else {}
        return {"companyId": str(company.pk), **response, **extra, "replayed": False, "reviewUrl": review_url(company, run_id)}


def revise(user, company, arguments, *, private_only=False):
    """Save text edits, each over the words that the agent read. The same request sent twice goes in once."""
    from content_factory.service_capabilities import require_writable
    from founder_articles import agents
    require_writable()
    run = owned_run(context_for(user, company), arguments["runId"], articles_only=True)
    article = _saved_article(run, arguments["runId"], private_only=private_only)
    try:
        revision = agents.revise(article, arguments["textEdits"], key=str(UUID(arguments["idempotencyKey"])), user=user)
    except agents.NotSaved as exc:
        raise ArticleOperationError({"detail": str(exc)}) from exc
    return _saved_article_payload(company, run, article, {"revision": revision, "previewPending": False, "pendingUpdate": False})


def publication(user, company, run_id):
    """Where an article stands on the website, and where its founder publishes it."""
    from founder_articles import agents, website
    run = owned_run(context_for(user, company), run_id, articles_only=True)
    article = _saved_article(run, run_id)
    return _saved_article_payload(company, run, article, {
        "publishing": website.progress_of(article), "instructions": agents.HOW_TO_PUBLISH})


