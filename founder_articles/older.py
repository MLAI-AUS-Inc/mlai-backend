"""Drafts from before articles were kept here.

They were written the older way, whose pages go away. So each gets a page of its own, with everything its founder changed
until then, and is read, changed and published there like every other article. It needs no website for that.

Each article moves once, in its newest finished version. A draft that waits for its founder's approval is finished: the
older way asks for that when everything is written. A try that stopped halfway moves only when there is nothing better. An
article that is on a website or on its way there at GitHub, was deleted, or is still being written stays as it is.
"""
from __future__ import annotations

from datetime import timedelta
from hashlib import sha256
import logging
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Max, Q

from . import runs, store, unwritten, website, writer
from .document import NotAnArticle
from .models import Article

logger = logging.getLogger(__name__)
# The writer throws a finished draft away after two weeks, but only when it runs out of room.
SINCE = timedelta(days=90)
# What said nothing for so long is at work no more.
DEAD = timedelta(days=1)
# The older way waits for a founder's approval with these.
WAITS = ("approval_required", "awaiting_approval")
# How the older table calls an article that may be on no website. Its pull request may have been closed since.
UNPUBLISHED = ("written", "pr_open", "pr_closed")
SOON, HALF_AN_HOUR, HOUR, MONTH = 300, 1_800, 3_600, 30 * 86_400


def waits_for_its_founder(run) -> bool:
    """Whether an article of the older way is written, and only its founder's approval is missing. Nobody works on it."""
    from content_factory.run_state import ARTICLE_WORKFLOWS

    if run.workflow not in ARTICLE_WORKFLOWS or run.status not in WAITS:
        return False
    from content_factory.vibe_marketing_views import _run_delivery_mode

    # The run that takes an article to the website has a state of its own. The words are with the one before it.
    return _run_delivery_mode(run) not in ("publish_code", "publish_webflow")


def move(now, *, time_is_up: Callable[[], bool]) -> Dict[str, int]:
    """Give each such draft its page. A startup is looked at as soon as one of its runs ended, and otherwise once an hour."""
    count = {"moved": 0, "broken": 0, "": 0}
    for startup in _startups(now):
        if time_is_up():
            break
        looked = f"founder-article:older:{startup['organization']}:{startup['count']}:{startup['newest']}"
        # While the older code takes articles off a website, that goes to its end there.
        if not cache.add(looked, 1, HOUR) or not website.writes_on_new_path(startup["organization"]):
            continue
        try:
            for listed, run in _drafts(startup["organization"], now, time_is_up):
                count[_bring(listed, run, looked)] += 1
        except Exception:
            # One startup never holds up the others.
            logger.exception("The drafts from before of startup %s could not be looked at.", startup["organization"])
            count["broken"] += 1
        if time_is_up():
            cache.delete(looked)
    return count


def _bring(listed, run, looked: str) -> str:
    """Move one draft. Says whether it ``moved`` or is ``broken``, and nothing when there was nothing to move now."""
    try:
        found = writer.finished_article(run.run_id)
        if found is None or found and not (found.get("complete") is True or runs.since_it_ended(run) >= unwritten.SETTLED):
            cache.set(looked, 1, SOON)
        elif not found:
            _without(run, looked)
        elif _keep(listed, run, found["document"]):
            return "moved"
    except NotAnArticle:
        logger.exception("The draft of run %s can't be moved.", run.run_id)
        _without(run, looked)
    except Exception:
        logger.exception("The draft of run %s could not be moved.", run.run_id)
        return "broken"
    return ""


# --- which drafts there are ----------------------------------------------------------------------------------------

def _counts(now) -> Q:
    """The runs to look at: the recent ones, and of any age those that wait for their founder or that the older table names
    as an article which isn't on a website."""
    from content_factory.models import WrittenArticle

    drafts = WrittenArticle.objects.filter(publish_status__in=UNPUBLISHED).exclude(source_run_id="").values("source_run_id")
    return Q(created_at__gte=now - SINCE) | Q(status__in=WAITS) | Q(run_id__in=drafts)


def _startups(now):
    """The startups that have a draft which may move, and what tells whether that changed since the last look."""
    from content_factory.run_state import ARTICLE_WORKFLOWS
    from workflow_runs.models import ContentFactoryRun

    return ContentFactoryRun.objects.filter(
        _counts(now), organization__isnull=False, workflow__in=ARTICLE_WORKFLOWS, status__in=(*runs.ENDED, *WAITS),
        founder_article__isnull=True, **{f"run_request__{runs.MARK}__isnull": True},
    ).order_by().values("organization").annotate(count=Count("pk"), newest=Max("pk"))


def _all_of(organization_id, now) -> List[Any]:
    """The runs of a startup to look at, newest first, and with them what they were made from and what was made of them,
    however old that is: it tells what became of an article."""
    from content_factory.run_state import ARTICLE_WORKFLOWS
    from content_factory.vibe_marketing_views import _run_source_run_id
    from workflow_runs.models import ContentFactoryRun

    articles = ContentFactoryRun.objects.select_related("organization").filter(organization=organization_id, workflow__in=ARTICLE_WORKFLOWS)
    every, new = {}, list(articles.filter(_counts(now)))
    while new:
        every.update((run.run_id, run) for run in new)
        made_from = {_run_source_run_id(run) for run in new} - every.keys()
        new = list(articles.filter(Q(run_id__in=made_from) | Q(run_request__source_run_id__in=[run.run_id for run in new]))
                   .exclude(run_id__in=every.keys()))
    return sorted(every.values(), key=lambda run: run.created_at, reverse=True)


def _drafts(organization_id, now, time_is_up: Callable[[], bool]) -> Iterator[Tuple[Any, Any]]:
    """What the older lists of a startup show as a draft: the run they name, and the one with its newest words."""
    from content_factory import vibe_marketing_views as views
    from content_factory.models import OrganizationContentConfig
    from content_factory.website_removal_manifest import shown_articles

    every = _all_of(organization_id, now)
    startup, by_id = every[0].organization, {run.run_id: run for run in every}
    config = OrganizationContentConfig.objects.filter(organization=startup).first()
    # A change that was asked for is a run of its own, and names the one before it. A first draft names the research it came from.
    before = {run.run_id: source if (source := views._run_source_run_id(run)) in by_id else "" for run in every}
    first = {run.pk: by_id[views._resolve_article_root_run_id(run.run_id, before)] for run in every}
    keywords = views._article_draft_keyword_by_root(every, before)
    topics = {run.pk: views._article_draft_job_key(first[run.pk], before, keywords) for run in every}
    at_work = {topics[run.pk] for run in every
               if run.status not in (*runs.ENDED, *WAITS, "cancelled", "denied") and run.updated_at >= now - DEAD}
    # An article that was finished has a row in the older table. The others are known by their topic, as in the older lists.
    rows = {row.source_run_id: row for row in shown_articles(startup).filter(publish_status__in=UNPUBLISHED)}
    known = views._written_article_identity_keys(startup)
    covered = {topics[run.pk] for run in every
               if runs.marked(run) or run.run_id in known["run_ids"] or views._article_draft_matches_written(run, known)}
    # A run that only took an article to GitHub is no version of it. Then the finished ones first, and the newest of each.
    versions = sorted((run for run in every if not (before[run.run_id] and views._is_publish_child_run(run)) and _may_move(run, config)),
                      key=_stopped_halfway)
    for run in versions:
        if time_is_up():
            return
        topic, row = topics[run.pk], rows.get(run.run_id)
        if topic in at_work or row is None and topic in covered:
            continue
        newest = next((one for one in versions if first[one.pk] is first[run.pk] and not cache.get(_gone(one))), None)
        if newest and not _may_be_at_github([one for one in every if topics[one.pk] == topic], row, config, now):
            covered.add(topic)
            yield run, newest


def _stopped_halfway(run) -> bool:
    from content_factory.vibe_marketing_views import _content_package_from_run

    return run.status in unwritten.STOPPED and not _content_package_from_run(run)


def _may_move(run, config) -> bool:
    from content_factory.founder_draft_views import posted_record
    from content_factory.founder_journey import is_hidden_run
    from content_factory.run_cancellation import DRAFT_DELETED_AT_KEY

    return (not runs.marked(run) and (run.status in runs.ENDED or waits_for_its_founder(run))
            and not is_hidden_run(run) and not (run.result or {}).get(DRAFT_DELETED_AT_KEY)
            # The founder told us where they put it themselves.
            and not posted_record(config, run.run_id).get("url"))


def _may_be_at_github(versions: Sequence[Any], row, config, now) -> bool:
    """Whether an article may be in a pull request that is open or was merged. As a draft it would be there a second time.
    The older table hears of a pull request late or never, so each one that a run names counts, until GitHub says that it
    was closed. When GitHub doesn't answer, that can still be found out as long as the website is connected. After that
    nobody can, and then a draft that can be read is worth more."""
    from content_factory.article_publication_evidence import URL_FIELDS, _surfaces, publication_state
    from content_factory.article_publish_status import apply_pull_request_state

    connection = config.website_connection if config else None
    may_be = connection is not None and connection.state in ("connected", "paused")
    links = {str(surface[key]) for run in versions if publication_state(run) != "setup_only"
             for surface in _surfaces(run.result or {}) for key in URL_FIELDS if surface.get(key)}
    if row is not None and row.publish_status == "pr_closed":
        links.discard(row.pr_url)
    elif row is not None and row.pr_url:
        links.add(row.pr_url)
    elif row is not None and row.publish_status == "pr_open":
        return may_be
    there = False
    for link in links:
        said = _at_github(link, config)
        if said and row is not None and link == row.pr_url and (changed := apply_pull_request_state(row, said, now=now)):
            row.save(update_fields=sorted(changed))
        there = there or (said["status"] != "pr_closed" if said else may_be)
    return there


def _at_github(link: str, config) -> Mapping:
    """What GitHub says about a pull request, and nothing when it doesn't tell. It is asked twice an hour at most."""
    from content_factory.article_publish_status import _github_pr_state

    key = f"founder-article:pull:{sha256(link.encode()).hexdigest()}"
    said = cache.get(key)
    if said is None:
        said = _github_pr_state(link, config) or {}
        cache.set(key, said, HALF_AN_HOUR)
    return said


# --- moving one ----------------------------------------------------------------------------------------------------

def _gone(run) -> str:
    """Known when the writer has no draft of this run, or none any more."""
    return f"founder-article:gone:{run.pk}"


def _without(run, looked: str) -> None:
    """There is nothing to move for this run. The version before it may still be there, so look again at the next sweep."""
    cache.set(_gone(run), 1, MONTH)
    cache.delete(looked)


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
    # The lists go by the day of the last change, and moving is none.
    day = unwritten.ended_at(current)
    Article.objects.filter(pk=article.pk).update(created_at=day, updated_at=day)
    current.run_request = {**(current.run_request or {}), runs.MARK: True}
    if current.status in WAITS:
        # Nobody has to approve a draft here. It is published from its own page.
        current.status, current.approval_state = "completed", "not_required"
    current.save(update_fields=["run_request", "status", "approval_state"])
    # The older table names an article by the run that wrote it. A version that stopped is not in there.
    WrittenArticle.objects.filter(organization=run.organization_id, source_run_id=listed.run_id).update(source_run_id=current.run_id)
    logger.info("founder_article_moved run=%s article=%s status=%s notes=%s", run.run_id, article.pk, run.status, len(article.document["notes"]))
    return article
