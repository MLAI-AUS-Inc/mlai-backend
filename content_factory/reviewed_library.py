"""Read the startup’s saved and older articles and research before filtering and pagination."""
from __future__ import annotations

import logging

from django.db import DatabaseError, transaction
from django.db.models.fields.json import KT, KeyTextTransform

from founder_articles.publishing import of

from .article_briefs import BriefError
from .article_briefs_store import open_briefs
from .article_placements import shown_articles
from .research_delivery import DELIVERY_KEY, POLICY
from .research_history import _options, delivered_runs
from .research_workspace import research_config, research_paused

logger = logging.getLogger(__name__)
PAGE_SIZE = 20


def _saved(org):
    rows = of(org).annotate(
        title=KT("document__title"), description=KT("document__description"),
        keyword=KeyTextTransform("target_keyword", "run__run_request"),
    ).values("pk", "title", "description", "keyword", "number", "updated_at", "run__run_id")
    for row in rows.iterator(chunk_size=100):
        yield row["run__run_id"], {
            "kind": "article", "id": str(row["pk"]), "title": row["title"],
            "updatedAt": row["updated_at"].isoformat(), "revision": row["number"],
        }, (row["description"], row["keyword"])


def _legacy(org):
    rows = shown_articles(org).values(
        "pk", "title", "primary_keyword", "created_at", "source_run_id", "run__run_id", "job__job_id",
    ).order_by("-created_at", "-pk")
    for row in rows.iterator(chunk_size=100):
        run_id = row["source_run_id"] or row["run__run_id"] or row["job__job_id"]
        yield run_id, {
            "kind": "legacy", "id": str(row["pk"]), "title": row["title"],
            "updatedAt": row["created_at"].isoformat(), "revision": None,
        }, (row["primary_keyword"],)


def articles_behind(org, records):
    """The library's own entry for the article that each of these topics is taken by, in their order.

    An article that can't be opened here any more still has its title, and ``kind`` and ``id`` are None. Without an
    article, as for a topic whose row only says that it was written, the whole entry is None.
    """
    runs = {record.run_id for record in records if record.run_id}
    rows = {record.article.pk for record in records if record.article}
    saved = {run_id: {"kind": "article", "id": str(pk), "title": title} for pk, run_id, title in of(org).filter(
        run__run_id__in=runs).annotate(title=KT("document__title")).values_list("pk", "run__run_id", "title")} if runs else {}
    shown = {pk: {"kind": "legacy", "id": str(pk), "title": title} for pk, title in shown_articles(org).filter(
        pk__in=rows).values_list("pk", "title")} if rows else {}
    return [saved.get(record.run_id) or (record.article and shown.get(record.article.pk)
            or record.article and {"kind": None, "id": None, "title": record.article.title}) or None for record in records]


def _research(org):
    config = research_config(org)
    if research_paused(config):
        return
    rows = delivered_runs(org, config)
    for row in rows.only("run_id", "run_request", "result", "updated_at").iterator(chunk_size=50):
        request, result = row.run_request or {}, row.result or {}
        if request.get("island_research_brief"):
            continue
        snapshot = result.get(DELIVERY_KEY)
        if request.get("settlement_policy") == POLICY and not snapshot:
            continue
        options = snapshot["results"] if snapshot else _options(result)
        if options is None:
            continue
        words = [item.get(field) for item in options if isinstance(item, dict)
                 for field in ("title", "suggested_title", "keyword", "query", "description")]
        title = (request.get("custom_topic_title") or request.get("custom_topic_keyword") or
                 request.get("content_island_name") or next((word for word in words if word), "Article ideas"))
        yield None, {"kind": "research", "id": row.run_id, "title": str(title),
                     "updatedAt": row.updated_at.isoformat(), "revision": None}, words


def _merge(sources, query, page):
    """Search all aliases of a durable run, but always open its current saved article."""
    records = {}
    for rows in sources:
        for run_id, item, words in rows:
            key = ("run", run_id) if run_id else (item["kind"], item["id"])
            record = records.setdefault(key, (item, []))
            record[1].extend([item["title"], *words])
    query = " ".join(query.split()).casefold()
    matches = [item for item, words in records.values()
               if not query or any(query in " ".join(word.split()).casefold() for word in words if isinstance(word, str))]
    matches.sort(key=lambda item: (item["updatedAt"], item["kind"], item["id"]), reverse=True)
    start = (page - 1) * PAGE_SIZE
    return {"total": len(matches), "items": matches[start:start + PAGE_SIZE], "hasMore": start + PAGE_SIZE < len(matches)}


def library(context, user, query, page):
    """Return a stable page. A failed source affects neither access checks nor the other sources."""
    if not isinstance(query, str) or len(query) > 512 or type(page) is not int or page < 1:
        raise BriefError(400, "invalid_search", "Check the search and page number.")
    with open_briefs(context, user) as scope:
        current = scope._context
        sources = [_saved, _legacy]
        if current.role == "owner":
            sources.append(_research)
        complete = []
        for source in sources:
            try:
                with transaction.atomic():
                    complete.append(list(source(current.organization)))
            except (DatabaseError, KeyError, ValueError, TypeError, AttributeError):
                logger.warning("reviewed_library_unavailable source=%s", source.__name__)
        return {**_merge(complete, query, page), "partial": len(complete) != len(sources)}
