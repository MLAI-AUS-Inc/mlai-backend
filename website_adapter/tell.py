"""Telling people how work on a website went: the founder when it is live or theirs to do, our staff when it is ours.

The scheduler calls ``sweep`` every minute. What was told is written on the job, so nobody hears the same thing twice.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any, Dict, Optional, Tuple

from django.db.models import F, Q
from django.utils import timezone

from .models import WebsiteJob
from .words import said

logger = logging.getLogger(__name__)

_DONE = "done"
_TOO_LATE = timedelta(days=2)           # Older good news is no news.
_NOT_YET = {WebsiteJob.PUBLISH: "Your article isn't on your website yet", WebsiteJob.CONNECT: "Connecting your website needs you",
            WebsiteJob.REMOVE: "Your article is still on your website", WebsiteJob.DISCONNECT: "Your website isn't disconnected yet"}


def sweep(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Tell what nobody was told yet."""
    now = now or timezone.now()
    waits = Q(state__in=(WebsiteJob.NEEDS_FOUNDER, WebsiteJob.NEEDS_US)) & ~Q(told=F("problem"))
    went_live = Q(kind=WebsiteJob.PUBLISH, state=WebsiteJob.DONE, ended_at__gte=now - _TOO_LATE) & ~Q(told=_DONE)
    told = 0
    for job in WebsiteJob.objects.filter(waits | went_live).select_related("connection__organization", "asked_by").defer("saved")[:50]:
        news = _DONE if job.state == WebsiteJob.DONE else job.problem
        try:
            _tell_staff(job) if job.state == WebsiteJob.NEEDS_US else _tell_founder(job)
        except Exception:
            logger.exception("website_work_not_told job=%s news=%s", job.pk, news)
            continue
        told += WebsiteJob.objects.filter(pk=job.pk).update(told=news)
    return {"status": "completed", "told": told}


def _tell_staff(job: WebsiteJob) -> None:
    from content_factory.founder_journey_alerts import queue_founder_journey_alert

    queue_founder_journey_alert(organization=job.connection.organization, alert_reason="website_work_needs_us", slot=f"{job.pk}-{job.problem}",
                                details={"work": job.kind, "problem": job.problem, "job": str(job.pk)})


def _tell_founder(job: WebsiteJob) -> None:
    from content_factory.founder_transitions import notify_website_work

    subject, body, button, link = _went_live(job) if job.state == WebsiteJob.DONE else (
        _NOT_YET.get(job.kind, "Your website needs you"), said(job.problem, host=_host(job))["words"], "Open MLAI", "")
    about = "article" if job.kind in (WebsiteJob.PUBLISH, WebsiteJob.REMOVE) else "website"        # Decides who on a team may hear it.
    notify_website_work(job.connection.organization, f"{about}:{job.pk}:{job.problem or _DONE}", subject=subject, body=body, button=button,
                        link=link, user=job.asked_by)


def _went_live(job: WebsiteJob) -> Tuple[str, str, str, str]:
    titles = [str(package.get("title") or "") for package in job.request.get("articles") or ()]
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
