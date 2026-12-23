"""Telling people how work on a website went: the founder when it is live or isn't, our staff when they have to act.

The scheduler calls ``sweep`` every minute. What was told is written on the job, so nobody hears the same thing twice.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone

from . import queue
from .models import WebsiteJob
from .shown import ENDED
from .words import said

logger = logging.getLogger(__name__)

_DONE, _CANCELLED = "done", "cancelled"
_TOO_LATE = timedelta(days=2)           # Older news is no news.
_NOBODY_CAME = 20                       # Minutes, before our staff hears that work is left waiting.
_NOT_YET = {WebsiteJob.PUBLISH: "Your article isn't on your website yet", WebsiteJob.CONNECT: "Connecting your website needs you",
            WebsiteJob.REMOVE: "Your article is still on your website", WebsiteJob.DISCONNECT: "Your website isn't disconnected yet"}
#: A founder pressed a button and may have left. They hear that it isn't done, also when only we can do something.
_PRESSED = (WebsiteJob.PUBLISH, WebsiteJob.REMOVE, WebsiteJob.DISCONNECT)


def sweep(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Tell what nobody was told yet. In shadow it only counts that."""
    from content_factory.founder_journey_alerts import alerts_since

    now = now or timezone.now()
    published = Q(kind=WebsiteJob.PUBLISH, ended_at__gte=now - _TOO_LATE)
    waits = Q(state__in=(WebsiteJob.NEEDS_FOUNDER, WebsiteJob.NEEDS_US)) & ~Q(told=F("problem"))
    went_live = published & Q(state=WebsiteJob.DONE) & ~Q(told=_DONE)
    came_to_nothing = published & Q(state=WebsiteJob.CANCELLED, result__has_any_keys=list(ENDED)) & ~Q(told=_CANCELLED)
    recent = Q(created_at__gte=alerts_since())
    news = WebsiteJob.objects.filter(recent, waits | went_live | came_to_nothing).select_related("connection__organization", "asked_by").defer("saved")
    left = queue.nobody_came(_NOBODY_CAME).filter(recent).select_related("connection__organization").defer("saved", "request")
    if settings.WEBSITE_ADAPTER_SHADOW_ENABLED:
        return {"status": "completed", "would_tell": news.count(), "left_waiting": left.count()}
    told = 0
    for job in news[:50]:
        what = job.state if job.state in queue.ENDED else job.problem
        try:
            if job.state == WebsiteJob.NEEDS_US:
                _tell_staff(job, what)
            if job.state != WebsiteJob.NEEDS_US or job.kind in _PRESSED:
                _tell_founder(job, what)
        except Exception:
            logger.exception("website_work_not_told job=%s news=%s", job.pk, what)
            continue
        told += WebsiteJob.objects.filter(pk=job.pk).update(told=what)
    for job in left[:5]:
        _tell_staff(job, "nobody_came")
    return {"status": "completed", "told": told}


def _tell_staff(job: WebsiteJob, news: str) -> None:
    """Once for each job and news, however often this is called."""
    from content_factory.founder_journey_alerts import queue_founder_journey_alert

    queue_founder_journey_alert(organization=job.connection.organization, alert_reason="website_work_needs_us", slot=f"{job.pk}-{news}",
                                details={"work": job.kind, "problem": news, "job": str(job.pk)})


def _tell_founder(job: WebsiteJob, news: str) -> None:
    from content_factory.founder_transitions import notify_website_work

    if news == _DONE:
        titles = _went_in(job)
        if not titles and job.request.get("articles"):
            return                      # Each of them has a job of its own now, and that one tells.
        subject, body, button, link = _is_live(job, titles)
    else:
        words = next((words for how, words in ENDED.items() if how in job.result), "") if news == _CANCELLED else said(job.problem, host=_host(job))["words"]
        only_the_page = job.kind == WebsiteJob.PUBLISH and not job.request.get("articles")
        subject = "Your articles page isn't on your website yet" if only_the_page else _NOT_YET.get(job.kind, "Your website needs you")
        body, button, link = words, "Open MLAI", ""
    about = "article" if job.kind in (WebsiteJob.PUBLISH, WebsiteJob.REMOVE) else "website"        # Decides who on a team may hear it.
    notify_website_work(job.connection.organization, f"{about}:{job.pk}:{news}", subject=subject, body=body, button=button, link=link, user=job.asked_by)


def _went_in(job: WebsiteJob) -> List[str]:
    left_out = {each.get("article_id") for each in job.result.get("left_out") or ()}
    return [str(package.get("title") or "") for package in job.request.get("articles") or () if package.get("article_id") not in left_out]


def _is_live(job: WebsiteJob, titles: Sequence[str]) -> Tuple[str, str, str, str]:
    where = (job.connection.site_url or job.connection.organization.domain or "your website").split("://")[-1].strip("/")
    link = str(job.result.get("link") or "")
    if not titles:
        return "Your articles page is live!", f"It is now on {where}.", "View your articles page", link
    if len(titles) == 1:
        return "Your article is live!", f"{titles[0][:180]} is now on {where}.", "View article", link
    return "Your articles are live!", f"{len(titles)} articles are now on {where}.", "View your articles", link


def _host(job: WebsiteJob) -> str:
    from .models import WebsiteSetup

    facts = WebsiteSetup.objects.filter(pk=job.connection_id).values_list("facts", flat=True).first() or {}
    return str(facts.get("host") or "")
