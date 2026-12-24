"""Drafts from before, of a startup whose website is looked after here now.

They were written the older way, and that way can put nothing on such a website. So each gets a page of its own, with
everything its founder changed until then, and is read, changed and published there like every other article. What moves
is what the older lists show as a draft: each article once, in its newest version. An article that is on a website, was
deleted or is still being written stays as it is.
"""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Tuple

from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Max

from . import runs, store, unwritten, website, writer
from .document import NotAnArticle
from .models import Article

logger = logging.getLogger(__name__)
# The writer throws a draft away after two weeks, but only when it runs out of room.
SINCE = timedelta(days=90)
# What said nothing for so long is at work no more.
DEAD = timedelta(days=1)
# How the older table calls an article that is on no website: never sent there, or its pull request was closed.
DRAFT = ("written", "pr_closed")
SOON, HOUR, MONTH = 300, 3_600, 30 * 86_400


def move(now, *, time_is_up: Callable[[], bool]) -> Dict[str, int]:
    """Give each such draft its page. A startup is looked at as soon as one of its runs ended, and otherwise once an hour."""
    count = {"moved": 0, "broken": 0}
    for startup in _startups(now):
        looked = f"founder-article:older:{startup['organization']}:{startup['count']}:{startup['newest']}"
        if time_is_up():
            break
        if not cache.add(looked, 1, HOUR):
            continue
        for listed, run in _drafts(startup["organization"], now):
            if time_is_up():
                cache.delete(looked)
                break
            try:
                found = writer.finished_article(run.run_id)
                if found is None or found and not (found.get("complete") is True or runs.since_it_ended(run) >= unwritten.SETTLED):
                    cache.set(looked, 1, SOON)
                elif not found:
                    _without(run, looked)
                elif _keep(listed, run, found["document"]):
                    count["moved"] += 1
            except NotAnArticle:
                logger.exception("The draft of run %s can't be moved.", run.run_id)
                _without(run, looked)
            except Exception:
                logger.exception("The draft of run %s could not be moved.", run.run_id)
                count["broken"] += 1
    return count


def _startups(now):
    """The startups that have a draft which may move, and what tells whether that changed since the last look."""
    from content_factory.run_state import ARTICLE_WORKFLOWS
    from workflow_runs.models import ContentFactoryRun

    return ContentFactoryRun.objects.filter(
        organization__in=website.startups(), workflow__in=ARTICLE_WORKFLOWS, status__in=runs.ENDED, created_at__gte=now - SINCE,
        founder_article__isnull=True, **{f"run_request__{runs.MARK}__isnull": True},
    ).order_by().values("organization").annotate(count=Count("pk"), newest=Max("pk"))


def _gone(run) -> str:
    """Known when the writer has no draft of this run any more. The older page still shows the words, to copy them."""
    return f"founder-article:gone:{run.pk}"


def _without(run, looked: str) -> None:
    """There is nothing to move for this run. The version before it may still be there, so look again at the next sweep."""
    cache.set(_gone(run), 1, MONTH)
    cache.delete(looked)


def _drafts(organization_id, now) -> Iterator[Tuple[Any, Any]]:
    """What the older lists of a startup show as a draft, newest first: the run they name, and the one with its newest words."""
    from content_factory import vibe_marketing_views as views
    from content_factory.models import OrganizationContentConfig
    from content_factory.run_state import ARTICLE_WORKFLOWS
    from content_factory.website_removal_manifest import shown_articles
    from workflow_runs.models import ContentFactoryRun

    every = list(ContentFactoryRun.objects.select_related("organization").filter(
        organization=organization_id, workflow__in=ARTICLE_WORKFLOWS, created_at__gte=now - SINCE).order_by("-created_at"))
    startup, by_id = every[0].organization, {run.run_id: run for run in every}
    config = OrganizationContentConfig.objects.filter(organization=startup).first()
    # A change that was asked for is a run of its own, and names the one before it. A first draft names the research it came from.
    before = {run.run_id: source if (source := views._run_source_run_id(run)) in by_id else "" for run in every}
    first = {run.pk: by_id[views._resolve_article_root_run_id(run.run_id, before)] for run in every}
    keywords = views._article_draft_keyword_by_root(every, before)
    topics = {run.pk: views._article_draft_job_key(first[run.pk], before, keywords) for run in every}
    at_work = {topics[run.pk] for run in every if run.status not in (*runs.ENDED, "cancelled", "denied") and run.updated_at >= now - DEAD}
    # An article that was finished has a row in the older table. The others are known by their topic, as in the older lists.
    in_table = set(shown_articles(startup).filter(publish_status__in=DRAFT).values_list("source_run_id", flat=True))
    known = views._written_article_identity_keys(startup)
    covered = {topics[run.pk] for run in every
               if runs.marked(run) or run.run_id in known["run_ids"] or views._article_draft_matches_written(run, known)}
    for run in every:
        topic = topics[run.pk]
        if topic in at_work or run.run_id not in in_table and topic in covered or not _may_move(run, config):
            continue
        newest = next((one for one in every if first[one.pk] is first[run.pk] and _may_move(one, config) and not cache.get(_gone(one))), None)
        if newest:
            covered.add(topic)
            yield run, newest


def _may_move(run, config) -> bool:
    from content_factory.founder_draft_views import is_delivered_content_only, posted_record
    from content_factory.founder_journey import is_hidden_run

    return (not runs.marked(run) and run.status in runs.ENDED and is_delivered_content_only(run) and not is_hidden_run(run)
            # The founder told us where they put it themselves.
            and not posted_record(config, run.run_id).get("url"))


@transaction.atomic
def _keep(listed, run, document: Mapping) -> Optional[Article]:
    """Save the draft as an article, and mark its run as one of this path."""
    from content_factory.models import OrganizationContentConfig, WrittenArticle
    from organizations.models import Organization
    from workflow_runs.models import ContentFactoryRun

    # In the order in which everything takes its locks, and with the weaker one, as in unwritten.close.
    Organization.objects.select_for_update(no_key=True).filter(pk=run.organization_id).first()
    current = ContentFactoryRun.objects.select_for_update(of=("self",)).select_related("organization").get(pk=run.pk)
    if not _may_move(current, OrganizationContentConfig.objects.filter(organization=run.organization_id).first()):
        return None
    article = store.keep(current, document)
    current.run_request = {**(current.run_request or {}), runs.MARK: True}
    current.save(update_fields=["run_request"])
    # The older table names an article by the run that wrote it. A version that stopped is not in there.
    WrittenArticle.objects.filter(organization=run.organization_id, source_run_id=listed.run_id).update(source_run_id=current.run_id)
    logger.info("founder_article_moved run=%s article=%s status=%s notes=%s", run.run_id, article.pk, run.status, len(article.document["notes"]))
    return article
