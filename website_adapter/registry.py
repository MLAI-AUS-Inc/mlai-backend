"""The registry of articles that the rest of MLAI goes by.

The daily brief and its search numbers, two badges, what a startup has reached, the reports for our staff and the lists in
older apps all ask one older table which articles are live: ``WrittenArticle``. The writer makes a row there for each
article. This app goes by the list of changes and never reads that table. It only makes it say the same, after each turn
that may have changed what is on a website.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Mapping
from urllib.parse import urlsplit

from django.db import transaction
from django.utils.dateparse import parse_datetime

from content_factory.article_editorial import ArticleEditorialConflict, upsert_written_article
from content_factory.models import ArticlePublishStatus, WrittenArticle
from content_factory.website_models import WebsiteConnection
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from .changes import what_is_on
from .models import WebsiteChange, WebsiteSetup

logger = logging.getLogger(__name__)

#: What a row says about an article that is on no website, as before it was published. Our pull requests are never named
#: there: older code would look after them.
_NOWHERE = {"publish_status": ArticlePublishStatus.WRITTEN, "article_url": None, "live_url": None, "canonical_url": "", "canonical_path": "",
            "live_verified_at": None, "on_main_verified_at": None, "on_main_commit_sha": ""}
_LONGEST_LINK = 200                     # What fits into its two older columns.


def follow(connection_id) -> None:
    """Every article of this startup that we saw on its website is live there, and one that came off isn't any more. It
    never fails: what is missed now comes right the next time, and nothing on a website goes by it."""
    try:
        with transaction.atomic():
            _follow(WebsiteConnection.objects.values_list("organization_id", flat=True).get(pk=connection_id))
    except Exception:
        logger.exception("article_registry_not_told connection=%s", connection_id)


def _follow(organization_id) -> None:
    from . import publishing            # It needs the queue, and the queue calls this.

    written = publishing._written()
    if written is None:
        return
    # As everybody does who writes there. The weaker lock lets the writer add rows of this startup meanwhile, while it holds a row that we want.
    startup = Organization.objects.select_for_update(no_key=True).get(pk=organization_id)
    changes = list(WebsiteChange.objects.filter(connection__organization=startup).defer("contents", "checked"))
    ours = {row.article_id for row in changes}
    from . import directory_jobs

    # An imported timestamp is history. Do not create a live registry entry
    # from it, or overwrite an already recorded public article on admission.
    protected = {record.pk: directory_jobs.target(record.connection) for record in
                 WebsiteSetup.objects.filter(connection__organization=startup).select_related("connection__organization")
                 .defer("method", "look", "notes") if directory_jobs.protected(record)}
    seen, historical = {}, set()
    for change in what_is_on(changes):
        if not change.landed.get("seen_live_at"):
            continue
        if change.connection_id in protected and (not change.landed.get("directory_verified")
                or change.landed.get("directory_target") != protected[change.connection_id]):
            historical.add(change.article_id)
            continue
        seen[change.article_id] = change.landed
    articles = {each["runId"]: each for each in written.listed(startup) if each["runId"] and each["id"] in ours}
    rows = {row.source_run_id: row for row in WrittenArticle.objects.select_for_update().filter(organization=startup, source_run_id__in=articles)}
    for run_id, article in articles.items():
        row, landed = rows.get(run_id), seen.get(article["id"])
        if landed and row:
            _save(row, _live(article, landed, row))
        elif landed:
            _add(startup, run_id, _live(article, landed))
        elif row and row.publish_status == ArticlePublishStatus.LIVE and article["id"] not in historical:
            _save(row, _NOWHERE)


def _live(article: Mapping[str, Any], landed: Mapping[str, Any], row=None) -> Dict[str, Any]:
    """What a row says about an article that is on its website. An edit leaves the day it went live as it is."""
    address = landed["address"]
    link = address if len(address) <= _LONGEST_LINK else None
    now = {"publish_status": ArticlePublishStatus.LIVE, "title": article["title"][:500], "article_url": link, "live_url": link,
           "canonical_url": address, "canonical_path": urlsplit(address).path}
    if row is None or row.live_verified_at is None:
        now["live_verified_at"] = now["on_main_verified_at"] = parse_datetime(landed["seen_live_at"])
        now["on_main_commit_sha"] = str(landed.get("commit") or "")
    return now


def _save(row: WrittenArticle, now: Mapping[str, Any]) -> None:
    changed = [name for name, value in now.items() if getattr(row, name) != value]
    for name in changed:
        setattr(row, name, now[name])
    if changed:
        row.save(update_fields=changed)


def _add(startup: Organization, run_id: str, now: Mapping[str, Any]) -> None:
    """The writer makes no row for a run that stopped, and its draft may have been good enough all the same. The page is
    what tells it from the others: two articles about one topic have the same name there."""
    from content_factory.vibe_marketing_views import _article_keyword_from_run

    run = ContentFactoryRun.objects.get(organization=startup, run_id=run_id)
    page = now["canonical_url"].partition("://")[2].partition("/")[2].strip("/")
    try:
        upsert_written_article(organization=startup, slug=page[:255], source_run_id=run_id, defaults={
            **now, "category": "featured", "primary_keyword": _article_keyword_from_run(run)[:500] or now["title"],
            "published_at": now["live_verified_at"], "run": run})
    except ArticleEditorialConflict as why:
        logger.warning("article_registry_refused run=%s why=%s", run_id, why)
