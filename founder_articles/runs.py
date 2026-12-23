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
from django.utils import timezone

from . import asked, progress, store, website, writer
from .document import NotAnArticle
from .models import Article
from .publishing import not_ready, package_of

logger = logging.getLogger(__name__)
MARK = "saved_article"
ENDED = ("completed", "failed", "blocked")
# A stopped run may be tried again on its own. Its half-finished draft waits this long for a better one.
SETTLED = timedelta(minutes=10)
# The writer clears a run after 14 days.
FINDABLE = timedelta(days=13)
FORGOTTEN = timedelta(days=7)
# A founder was told that they will hear from us, so a finished draft we can't get at is for our staff by then.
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
    seen.status, seen.resume_available = "completed" if article else "running", False
    seen.result = {key: value for key, value in (run.result or {}).items() if key not in ("livePreview", "live_preview")}
    return seen, article


def _on_its_way(run) -> bool:
    """Whether a finished draft still has to come here. That takes a moment, and longer when the writer can't be reached."""
    from content_factory.founder_journey import is_hidden_run

    return marked(run) and run.status == "completed" and not is_hidden_run(run)


def address(article, company_id) -> str:
    """Where the apps show an article."""
    return f"/my-startup/articles/{article.pk}?{urlencode({'company_id': str(company_id)})}"


def request_of(data: Mapping) -> Dict[str, Any]:
    """The same request for an article, asking for the article and nothing on a website."""
    from content_factory.portable_drafts import copy_ready_request

    return copy_ready_request(data)


def again(run, data: Mapping, *, organization, user) -> Dict[str, Any]:
    """The request for another try at a draft that could not be written. It is written where this startup writes now."""
    if not marked(run) and not website.writes_on_new_path(organization, user):
        return dict(data)
    return {**request_of(data), "github_repo": "", MARK: True}


def start(request):
    """Start an article on this path. None for a startup that still writes on the older one."""
    from content_factory.paid_article_commands import execute
    from content_factory.vibe_marketing_views import start_article_generation
    from content_factory.website_views import _context

    context, _config, error = _context(request, portable=True)
    if error is not None or not website.writes_on_new_path(context.organization, request.user):
        return None
    data = request_of(request.data)
    return execute(context=context, user=request.user, data=data, header=request.headers.get("Idempotency-Key"),
                   start=lambda: start_article_generation(user=request.user, context=context, data=data))


def _wait(name: str, seconds: float) -> bool:
    """True when this may be tried now. The next try is this many seconds away."""
    return bool(cache.add(f"founder-article:{name}", 1, max(1, int(seconds))))


def fetch(run, *, someone_waits: bool = False) -> Optional[Article]:
    """The article of a run. Its draft is fetched the first time there is one."""
    from content_factory.founder_journey import is_hidden_run

    article = article_of(run)
    if article is not None or not marked(run) or run.status not in ENDED or is_hidden_run(run):
        return article
    ended = _since_it_ended(run)
    if not (_wait(f"seen:{run.pk}", 5) if someone_waits else _wait(f"swept:{run.pk}", min(max(50.0, ended.total_seconds() / 4), 3_600))):
        return None
    found = writer.finished_article(run.run_id)
    if found is None or not (found.get("complete") is True or ended >= SETTLED or _given_up(run)):
        return None
    try:
        article = store.keep(run, found["document"])
    except NotAnArticle:
        logger.exception("The draft of run %s can't be kept.", run.run_id)
        return None
    logger.info("founder_article_kept run=%s article=%s status=%s notes=%s", run.run_id, article.pk, run.status, len(article.document["notes"]))
    if not not_ready(article):
        website.start_check(run.organization, package_of(article), _started_by(run))
    return article


def _since_it_ended(run) -> timedelta:
    return timezone.now() - (run.last_event_emitted_at or run.updated_at)


def _given_up(run) -> bool:
    """Whether nothing will try this run again."""
    healing = run.result.get("self_heal_v1") if isinstance(run.result, dict) else None
    return isinstance(healing, dict) and healing.get("last_action") in ("stop", "none")


def _started_by(run):
    from django.contrib.auth import get_user_model

    user_id = str(run.run_request.get("roo_points_requested_by_user_id") or "")
    return get_user_model().objects.filter(pk=int(user_id)).first() if user_id.isdigit() else None


def collect(now=None, *, clock=time.monotonic) -> Dict[str, Any]:
    """Every minute: keep each draft that is finished, and bring in what founders asked for before they left."""
    from content_factory.founder_journey_alerts import queue_founder_journey_alert
    from workflow_runs.models import ContentFactoryRun

    now, deadline = now or timezone.now(), clock() + SECONDS
    saved = settled = 0
    runs = ContentFactoryRun.objects.select_related("organization").filter(
        **{f"run_request__{MARK}": True}, status__in=ENDED, founder_article__isnull=True, organization__isnull=False,
        created_at__gte=now - FINDABLE).order_by("-created_at")[:200]
    for run in runs:
        if clock() >= deadline:
            break
        if fetch(run) is not None:
            saved += 1
        elif run.status == "completed" and _since_it_ended(run) >= OVERDUE and _wait(f"overdue:{run.pk}", 86_400):
            queue_founder_journey_alert(organization=run.organization, alert_reason="finished_draft_not_saved", run=run)
    for article in Article.objects.select_related("organization", "run").exclude(working={}).order_by("pk")[:200]:
        if clock() >= deadline:
            break
        settled += asked.settle(article, forget_before=now - FORGOTTEN)
    return {"status": "completed", "saved": saved, "settled": settled}


def about(article: Optional[Article]) -> Optional[Dict[str, str]]:
    """What an app needs to open the article of a run instead of the run."""
    return {"id": str(article.pk), "title": article.document["title"]} if article else None


def told(run, article: Optional[Article]) -> Dict[str, Any]:
    """What a marked run says besides what every run says: how to open its article, and how far the writing is until then."""
    return {"article": about(article), "writing": None if article else progress.lines(run)} if marked(run) else {}
