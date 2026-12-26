"""From a run of the writer to a saved article: how an article is asked for, and when its draft is fetched.

A marked run belongs to this path. It is written without any website, so the state of a website can neither hold it
up nor stop it, and its draft is kept here as soon as there is one. Runs without the mark belong to the older path,
and nothing here touches them.
"""
from __future__ import annotations

from copy import copy
from datetime import timedelta
import logging
import time
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlencode

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from . import MARK, asked, older, progress, store, unwritten, website, writer
from .document import NotAnArticle
from .models import Article
from .publishing import package_of

logger = logging.getLogger(__name__)
ENDED = ("completed", *unwritten.STOPPED)
# The writer clears a run after 14 days.
FINDABLE = timedelta(days=13)
FORGOTTEN = timedelta(days=7)
# A founder was told that they will hear from us. When the writer still can't say what became of their article, it is for our staff.
OVERDUE = timedelta(hours=1)
SECONDS = 20
READY = "Read it and change anything you like. Nothing is on your website until you publish it."
# What the older screens do to a draft. An article is changed, tried again and published from its own page.
OLDER_STEPS = frozenset({"restart", "resume", "revise", "regenerate-image", "regenerate-images", "retry-preview-quality",
                         "promote-bundle", "publish-pr", "approve", "merge-publish-pr"})


def marked(run) -> bool:
    request = getattr(run, "run_request", None)
    return isinstance(request, dict) and request.get(MARK) is True


def kept(run) -> bool:
    """Whether the draft of a run was kept, also when the founder threw it away since. That run did what it was paid for."""
    return marked(run) and Article.objects.filter(run_id=run.pk).exists()


def article_of(run) -> Optional[Article]:
    """The article of a run, unless the founder threw it away. Only a marked run is looked up."""
    from content_factory.founder_journey import is_hidden_run

    return None if not marked(run) or is_hidden_run(run) else Article.objects.filter(run_id=run.pk).first()


def moved(run) -> Optional[Dict[str, str]]:
    """What an app that is too old for an article's page is told. None for every draft that has no such page."""
    article = article_of(run)
    return {"detail": "This article opens in the newest version of MLAI Chat. Update the app to read and change it.",
            "code": "article_moved", "articleId": str(article.pk)} if article else None


def shown(run, *, someone_waits: bool = False):
    """The run as a founder should see it, and its article: finished once that can be read, and at work until then.

    Only for showing: the run itself stays as it is. ``someone_waits``: a founder looks at this run now.
    """
    article = fetch(run, someone_waits=True) if someone_waits else article_of(run)
    if article is None and not _on_its_way(run):
        return run, None
    seen = copy(run)
    seen.status, seen.resume_available, seen.error = "completed" if article else "running", False, ""
    seen.held_up = "" if article else progress.held_up(run)
    # As long as a stopped run may be tried again, what stopped it is our business.
    told = (run.result or {}) if article or run.status == "completed" else {}
    seen.result = {key: value for key, value in told.items() if key not in ("livePreview", "live_preview")}
    return seen, article


def _on_its_way(run) -> bool:
    """Whether an article may still come of a run that ended: its draft has to come here first, or a stopped run is
    tried again."""
    from content_factory.founder_journey import is_hidden_run

    return marked(run) and run.status in ENDED and not is_hidden_run(run) and not unwritten.closed(run)


def being_written(organization) -> list:
    """The runs of this startup whose article is being written now, or will be tried again. The newest comes first."""
    from content_factory.founder_journey import ACTIVE_STATUSES
    from content_factory.run_state import ARTICLE_WORKFLOWS
    from workflow_runs.models import ContentFactoryRun

    runs = ContentFactoryRun.objects.filter(
        Q(status__in=ACTIVE_STATUSES) | Q(status__in=ENDED, **{f"run_request__{MARK}": True}), organization=organization,
        workflow__in=ARTICLE_WORKFLOWS, founder_article__isnull=True, created_at__gte=timezone.now() - FINDABLE)
    return [run for run in runs.order_by("-created_at")
            if (run.status in ACTIVE_STATUSES or _on_its_way(run)) and not unwritten.paid_back(run)]


def address(article, company_id) -> str:
    """Where the apps show an article."""
    return f"/my-startup/articles/{article.pk}?{urlencode({'company_id': str(company_id)})}"


def request_of(data: Mapping) -> Dict[str, Any]:
    """The same request for an article, asking for the article and nothing on a website."""
    from content_factory.portable_drafts import copy_ready_request

    # What became of an older wish for the website doesn't hold an article back.
    return {key: value for key, value in copy_ready_request(data).items() if key not in ("resolved_delivery_mode", "resolvedDeliveryMode")}


def again(run, data: Mapping, *, organization) -> Dict[str, Any]:
    """The request for another try at a draft that could not be written. It is written where this startup writes now."""
    if not marked(run) and not website.writes_on_new_path(organization):
        return dict(data)
    return {**request_of(data), "github_repo": "", MARK: True}


def start(request):
    """Start an article on this path. None for a startup that still writes on the older one."""
    from content_factory.paid_article_commands import execute
    from content_factory.vibe_marketing_views import start_article_generation
    from content_factory.website_views import _context

    context, _config, error = _context(request, portable=True)
    if error is not None or not website.writes_on_new_path(context.organization):
        return None
    data = request_of(request.data)
    website.renew_look(context.organization)  # It takes less time than an article.
    return execute(context=context, user=request.user, data=data, header=request.headers.get("Idempotency-Key"),
                   start=lambda: start_article_generation(user=request.user, context=context, data=data))


def _wait(name: str, seconds: float) -> bool:
    """True when this may be tried now. The next try is this many seconds away."""
    return bool(cache.add(f"founder-article:{name}", 1, max(1, int(seconds))))


def fetch(run, *, someone_waits: bool = False) -> Optional[Article]:
    """The article of a run. Its draft is fetched the first time there is one."""
    from content_factory.founder_journey import is_hidden_run

    article = article_of(run)
    if article is not None or not marked(run) or run.status not in ENDED or is_hidden_run(run) or unwritten.closed(run):
        return article
    since, given_up = since_it_ended(run), unwritten.given_up(run)
    if someone_waits:
        due = _wait(f"seen:{run.pk}", 5)
    else:
        # Less and less often, and at once when a run ended again or nothing will try it any more.
        due = _wait(f"swept:{run.pk}:{unwritten.ended_at(run).timestamp():.0f}:{given_up}", min(max(50.0, since.total_seconds() / 4), 3_600))
    found = writer.finished_article(run.run_id) if due else None
    if found is None or (found and not (found.get("complete") is True or since >= unwritten.SETTLED or given_up)):
        return None
    article = _keep(run, found["document"]) if found else None
    if article is None and not someone_waits:
        unwritten.close(run)
    return article


def _keep(run, document: Mapping) -> Optional[Article]:
    try:
        article = store.keep(run, document)
    except NotAnArticle:
        logger.exception("The draft of run %s can't be kept.", run.run_id)
        return None
    logger.info("founder_article_kept run=%s article=%s status=%s notes=%s", run.run_id, article.pk, run.status, len(article.document["notes"]))
    website.renew_look(run.organization)
    # Also one that its founder has to look at first: they see it on their own website when they come back.
    website.start_check(run.organization, package_of(article), _started_by(run))
    return article


def _tell_of_stop(run) -> bool:
    """Tell the writer of a stop that it didn't hear. True when it was told now."""
    from content_factory.dispatch_binding import run_is_dispatch_token_keyed
    from content_factory.dispatch_models import ContentFactoryDispatchOutbox

    if not _wait(f"stop:{run.pk}", min(max(50.0, since_it_ended(run).total_seconds() / 4), 3_600)):
        return False
    if run_is_dispatch_token_keyed(run):
        # The writer never gave this order a name of its own. As long as it may have the order, it is looked for.
        heard = not ContentFactoryDispatchOutbox.objects.filter(
            client_request_id=run.run_id, state__in=("pending", "delivering", "awaiting_resolution")).exists()
    else:
        heard = writer.stop(run.run_id, run.result.get("cancellation_reason"), run.result.get("cancelled_by"))
    if heard:
        unwritten.writer_knows(run)
        logger.info("founder_article_stop_told run=%s after=%ss", run.run_id, int(since_it_ended(run).total_seconds()))
    return heard


def since_it_ended(run) -> timedelta:
    return timezone.now() - unwritten.ended_at(run)


def _started_by(run):
    from django.contrib.auth import get_user_model

    user_id = str(run.run_request.get("roo_points_requested_by_user_id") or "")
    return get_user_model().objects.filter(pk=int(user_id)).first() if user_id.isdigit() else None


def collect(now=None, *, clock=time.monotonic) -> Dict[str, Any]:
    """Every minute: keep each draft that is finished, close the runs that will not bring one, tell the writer of the stops
    that it missed, bring in what founders asked for before they left, and give the drafts from before a page once their
    startup's website is looked after here."""
    from content_factory.founder_journey_alerts import queue_founder_journey_alert
    from workflow_runs.models import ContentFactoryRun

    now, deadline = now or timezone.now(), clock() + SECONDS
    saved = closed = told = settled = broken = 0
    reason = "result__article_terminal_refund__settlement_reason"
    runs = ContentFactoryRun.objects.select_related("organization").filter(
        Q(**{f"{reason}__isnull": True}) | ~Q(**{reason: unwritten.REASON}) | Q(result__reconciliation_refund_pending=True),
        **{f"run_request__{MARK}": True}, status__in=ENDED, founder_article__isnull=True, organization__isnull=False,
        created_at__gte=now - FINDABLE).order_by("-created_at")[:200]
    for run in runs:
        if clock() >= deadline:
            break
        try:
            if unwritten.closed(run):
                unwritten.give_back(run)
            elif fetch(run) is not None:
                saved += 1
            elif unwritten.closed(run):
                closed += 1
            elif (run.status == "completed" or unwritten.given_up(run)) and since_it_ended(run) >= OVERDUE and _wait(f"overdue:{run.pk}", 86_400):
                queue_founder_journey_alert(organization=run.organization, alert_reason="finished_draft_not_saved", run=run)
        except Exception:
            # One startup's article never holds up the others.
            logger.exception("The article of run %s could not be looked after.", run.run_id)
            broken += 1
    for run in ContentFactoryRun.objects.filter(result__article_terminal_refund__writer_knows=False, status="cancelled",
                                                created_at__gte=now - FINDABLE).order_by("-created_at")[:200]:
        if clock() >= deadline:
            break
        try:
            told += _tell_of_stop(run)
        except Exception:
            logger.exception("The writer could not be told that run %s was stopped.", run.run_id)
            broken += 1
    for article in Article.objects.select_related("organization", "run").exclude(working={}).order_by("pk")[:200]:
        if clock() >= deadline:
            break
        try:
            settled += asked.settle(article, forget_before=now - FORGOTTEN)
        except Exception:
            logger.exception("What was asked of article %s could not be settled.", article.pk)
            broken += 1
    try:
        from_before = older.move(now, time_is_up=lambda: clock() >= deadline)
    except Exception:
        logger.exception("The drafts from before could not be looked at.")
        from_before = {"moved": 0, "broken": 1}
    return {"status": "completed", "saved": saved, "closed": closed, "told": told, "settled": settled, "moved": from_before["moved"],
            "broken": broken + from_before["broken"]}


def about(article: Optional[Article]) -> Optional[Dict[str, str]]:
    """What an app needs to open the article of a run instead of the run."""
    return {"id": str(article.pk), "title": article.document["title"]} if article else None


def told(run, article: Optional[Article]) -> Dict[str, Any]:
    """What a marked run says besides what every run says: how to open its article, how far the writing is until then,
    and when there will be none, why, and what became of the points."""
    from content_factory.founder_journey import is_owner_initiated_stop

    if not marked(run):
        return {}
    words = {"article": about(article), "writing": None if article else progress.lines(run)}
    if article is None and unwritten.over(run):
        said = unwritten.last_word(run)
        words["copyId"], words["lastWord"] = "stopped", {
            "headline": said["headline"], "body": said["body"], "button": said["next"]["label"], "runId": said["next"]["runId"]}
    if "copyId" in words or article is None and is_owner_initiated_stop(run):
        words["pointsOutcome"] = unwritten.points(run)
    return words
