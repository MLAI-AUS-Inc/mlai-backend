"""Telling people how work on a website went: the founder when it is live or isn't, our staff when they have to act.

The scheduler calls ``sweep`` every minute. What was told is written on the job, so nobody hears the same thing twice.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any, Dict, Optional, Tuple

from django.db.models import F, Q
from django.utils import timezone

from . import queue, ways_out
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
    """Tell what nobody was told yet."""
    now = now or timezone.now()
    pressed = Q(kind__in=_PRESSED, ended_at__gte=now - _TOO_LATE)
    waits = Q(state__in=(WebsiteJob.NEEDS_FOUNDER, WebsiteJob.NEEDS_US)) & ~Q(told=F("problem"))
    went_well = pressed & Q(state=WebsiteJob.DONE) & ~Q(told=_DONE)
    came_to_nothing = pressed & Q(state=WebsiteJob.CANCELLED, result__has_any_keys=list(ENDED)) & ~Q(told=_CANCELLED)
    told, jobs = 0, WebsiteJob.objects.select_related("connection__organization", "asked_by").defer("saved")
    for job in jobs.filter(waits | went_well | came_to_nothing)[:50]:
        news = job.state if job.state in queue.ENDED else job.problem
        try:
            if job.state == WebsiteJob.NEEDS_US:
                _tell_staff(job, news)
            if job.state != WebsiteJob.NEEDS_US or job.kind in _PRESSED:
                _tell_founder(job, news)
        except Exception:
            logger.exception("website_work_not_told job=%s news=%s", job.pk, news)
            continue
        told += WebsiteJob.objects.filter(pk=job.pk).update(told=news)
    for job in queue.nobody_came(_NOBODY_CAME).select_related("connection__organization").defer("saved", "request")[:5]:
        _tell_staff(job, "nobody_came")
    return {"status": "completed", "told": told}


def _tell_staff(job: WebsiteJob, news: str) -> None:
    """Once for each job and news, however often this is called."""
    from content_factory.founder_journey_alerts import queue_founder_journey_alert

    queue_founder_journey_alert(organization=job.connection.organization, alert_reason="website_work_needs_us", slot=f"{job.pk}-{news}",
                                details={"work": job.kind, "problem": news, "job": str(job.pk)})


def _tell_founder(job: WebsiteJob, news: str) -> None:
    from content_factory.founder_transitions import notify_website_work

    off = job.kind in (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT)
    if off and news in (_DONE, _CANCELLED):
        subject, body = ways_out.ended(job)
        if ways_out.is_left(job):
            body += " Something in your own pages may need a look: MLAI shows you where."
        button, link = "Open MLAI", ""
    elif news == _DONE:
        subject, body, button, link = _went_live(job)
    else:
        words = next((words for how, words in ENDED.items() if how in job.result), "") if news == _CANCELLED else said(job.problem, host=_host(job), off=off)["words"]
        subject, body, button, link = _NOT_YET.get(job.kind, "Your website needs you"), words, "Open MLAI", ""
    about = "article" if job.kind in (WebsiteJob.PUBLISH, WebsiteJob.REMOVE) else "website"        # Decides who on a team may hear it.
    notify_website_work(job.connection.organization, f"{about}:{job.pk}:{news}", subject=subject, body=body, button=button, link=link, user=job.asked_by)


def _went_live(job: WebsiteJob) -> Tuple[str, str, str, str]:
    left_out = {each.get("article_id") for each in job.result.get("left_out") or ()}
    titles = [str(package.get("title") or "") for package in job.request.get("articles") or () if package.get("article_id") not in left_out]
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
