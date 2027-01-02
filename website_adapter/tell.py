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

from . import leaving, older, queue, registry, ways_out
from .changes import what_is_on
from .models import WebsiteChange, WebsiteJob, WebsiteSetup
from .shown import ENDED, looks_different, to_open
from .words import BESIDE, NOT_SHOWN, WITH_THE_FIRST, not_seen, said

logger = logging.getLogger(__name__)

_DONE, _CANCELLED = "done", "cancelled"
_TOO_LATE = timedelta(days=2)           # Older news is no news.
_NOBODY_CAME = 20                       # Minutes, before our staff hears that work is left waiting.
_NOT_YET = {WebsiteJob.PUBLISH: "Your article isn't on your website yet", WebsiteJob.CONNECT: "Your website isn't ready for articles yet",
            WebsiteJob.DISCONNECT: "Your website isn't disconnected yet"}
#: How preparing an articles page ended, by where it stands now (``directory.read``). What isn't here is no news.
_PAGE = {
    "awaiting_review": ("Your articles page is ready to check", "We made a private preview of it. Have a look, and save it when you like it. Your website stays as it "
                        "is until you publish an article.", "See my articles page"),
    "decision_needed": ("Choose where your articles go", "Your website has more than one page for articles. Choose the one for yours, and we make a preview of it.",
                        "Choose the page"),
    "destination_pending": ("Check that this is your website", "We couldn't tell whether visitors see the website that you connected. Have a look at both pictures. "
                            "Your website stays as it is.", "Check my website"),
    "superseded": ("Your articles page isn't ready yet", "We couldn't finish it. Check again in MLAI, and we make it once more. Your website stays as it is.",
                   "Open MLAI"),
    "preview_unavailable": ("Your articles page isn't ready yet", "We couldn't show you a preview of it. Make a new one in MLAI. Your website stays as it is.",
                            "Open MLAI"),
}
_STUCK = {"superseded": "articles_page_unfinished", "preview_unavailable": "articles_page_unfinished", "destination_pending": "articles_page_uncertain"}
#: A founder pressed a button and may have left. They hear that it isn't done, also when only we can do something.
_PRESSED = (WebsiteJob.CONNECT, WebsiteJob.PUBLISH, WebsiteJob.REMOVE, WebsiteJob.DISCONNECT)


def sweep(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Tell what nobody was told yet, about work from ``ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE`` on. While
    ``MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED`` is off founders get no letters, and what they would have read counts as
    told: switching it on later sends them nothing old."""
    from content_factory.founder_journey_alerts import alerts_since

    now = now or timezone.now()
    ended = leaving.sweep(now)["ended"]        # They need nobody, so nobody has to hear that no worker came.
    pressed = Q(kind__in=_PRESSED, ended_at__gte=now - _TOO_LATE)
    waits = Q(state__in=(WebsiteJob.NEEDS_FOUNDER, WebsiteJob.NEEDS_US)) & ~Q(told=F("problem"))
    only_the_address = Q(kind=WebsiteJob.CONNECT, problem="") & ~Q(result__has_any_keys=["articles_at", "directory"])
    went_well = pressed & Q(state=WebsiteJob.DONE) & ~only_the_address & ~Q(told=_DONE)
    came_to_nothing = pressed & Q(state=WebsiteJob.CANCELLED, result__has_any_keys=list(ENDED)) & ~Q(told=_CANCELLED)
    told, jobs = 0, WebsiteJob.objects.filter(created_at__gte=alerts_since()).select_related("connection__organization", "asked_by").defer("saved")
    for job in jobs.filter(waits | went_well | came_to_nothing).order_by("ended_at")[:50]:        # Their letters come in the order it happened.
        news = job.state if job.state in queue.ENDED else job.problem
        if news == _DONE and "directory_v1" in job.request:
            from .directory_jobs import state, verified_here
            record = WebsiteSetup.objects.filter(pk=job.connection_id).only("facts").first()
            release = state(record).get("release", {})
            if job.kind == WebsiteJob.CONNECT or release.get("job") != str(job.pk) or not verified_here(record, job.connection):
                try:
                    told += bool(job.kind == WebsiteJob.CONNECT and state(record).get("job") == str(job.pk) and _tell_page(job, news))
                except Exception:
                    logger.exception("website_work_not_told job=%s news=%s", job.pk, news)
                    continue
                WebsiteJob.objects.filter(pk=job.pk).update(told=news)
                continue
        if news == _DONE:
            registry.follow(job.connection_id)          # Once more, in case it was missed when the job ended.
        try:
            if job.state == WebsiteJob.NEEDS_US:
                _tell_staff(job, news)
            if job.state != WebsiteJob.NEEDS_US or job.kind in _PRESSED:
                _tell_founder(job, news)
        except Exception:
            logger.exception("website_work_not_told job=%s news=%s", job.pk, news)
            continue
        told += WebsiteJob.objects.filter(pk=job.pk).update(told=news)
    spent = queue.money_is_spent()
    for job in queue.nobody_came(_NOBODY_CAME).select_related("connection__organization").defer("saved", "request")[:5]:
        _tell_staff(job, "todays_money_is_spent" if spent and job.kind in queue.WAITS_FOR_MONEY else "nobody_came")
    return {"status": "completed" if settings.MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED else "shadow", "told": told, "ended": ended}


def _tell_staff(job: WebsiteJob, news: str) -> None:
    """Once for each job and news, however often this is called."""
    from content_factory.founder_journey_alerts import queue_founder_journey_alert

    queue_founder_journey_alert(organization=job.connection.organization, alert_reason="website_work_needs_us", slot=f"{job.pk}-{news}",
                                details={"work": job.kind, "problem": news, "job": str(job.pk)})


def _tell_founder(job: WebsiteJob, news: str) -> None:
    from content_factory.founder_transitions import notify_website_work

    if not set(queue.BY_ITSELF).isdisjoint(job.about):
        return                          # They only opened a screen, or changed their own code, and read it here.
    off = job.kind in (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT)
    if off and news in (_DONE, _CANCELLED):
        subject, body = ways_out.ended(job, _facts(job) or {})
        if ways_out.is_left(job):
            body += " Something in your own pages may need a look: MLAI shows you where."
        button, link = "Open MLAI", ""
    elif news == _DONE and job.problem:
        subject, body, button, link = "We can't add articles to your website", f"{said(job.problem, host=_host(job))['words']} {job.result.get('detail') or ''}".strip(), "Open MLAI", ""
    elif news == _DONE and job.kind == WebsiteJob.CONNECT:
        subject, body, button, link = _is_ready(job)
    elif news == _DONE:
        titles = _went_in(job)
        if not titles and job.request.get("articles"):
            return                      # Each of them has a job of its own now, and that one tells.
        subject, body, button, link = _is_live(job, titles)
    else:
        words = next((words for how, words in ENDED.items() if how in job.result), "") if news == _CANCELLED else said(job.problem, host=_host(job), off=off)["words"]
        if job.problem in NOT_SHOWN and not off:
            words = f"{words} {looks_different(_facts(job) or {}, _changes(job), inside=True)}".strip()
        if job.kind == WebsiteJob.PUBLISH and not job.request.get("articles"):
            subject = "Your articles page isn't on your website yet"
        elif job.kind == WebsiteJob.PUBLISH and (changed := _only_changes(job)):
            subject = "Your changes aren't on your website yet" if changed > 1 else "Your change isn't on your website yet"
        else:
            subject = ways_out.still_there(job) if job.kind == WebsiteJob.REMOVE else _NOT_YET.get(job.kind, "Your website needs you")
        body, button, link = words, "Open MLAI", ""
    about = "article" if job.kind in (WebsiteJob.PUBLISH, WebsiteJob.REMOVE) else "website"        # Decides who on a team may hear it.
    notify_website_work(job.connection.organization, f"{about}:{job.pk}:{news}", subject=subject, body=body, button=button, link=link, user=job.asked_by)


def _tell_page(job: WebsiteJob, news: str) -> bool:
    """A founder pressed, and waited for the better part of an hour. They hear that there is something to look at, and that there
    isn't. In that case one of us hears it too: a page that we can't finish is our fault, and the next founder's as well."""
    from content_factory.founder_transitions import notify_website_work
    from . import directory

    page = directory.read(job.connection.organization, None, None, summary=True)
    state = page["review"]["state"] if page else ""
    if state not in _PAGE:
        return False
    if state in _STUCK and page["comparison"]["state"] != "differs":
        _tell_staff(job, _STUCK[state])
    subject, body, button = _PAGE[state]
    notify_website_work(job.connection.organization, f"website:{job.pk}:{news}", subject=subject, body=body, button=button, user=job.asked_by)
    return True


def _is_ready(job: WebsiteJob) -> Tuple[str, str, str, str]:
    words = WITH_THE_FIRST if job.result.get("changes_code") and not job.result.get("had_articles") else BESIDE
    return "Your website is ready for articles", f"{words} {looks_different(_facts(job) or {}, _changes(job))}".strip(), "Write an article", ""


def _went_in(job: WebsiteJob) -> List[str]:
    left_out = {each.get("article_id") for each in job.result.get("left_out") or ()}
    return [str(package.get("title") or "") for package in job.request.get("articles") or () if package.get("article_id") not in left_out]


def _only_changes(job: WebsiteJob) -> int:
    """How many articles this changes, when visitors had every one of them already in another version. Then only the change is news."""
    asked = {str(package.get("article_id") or ""): package.get("version") for package in job.request.get("articles") or ()}
    rows = WebsiteChange.objects.filter(connection_id=job.connection_id).defer("contents")
    before = {row.article_id for row in what_is_on(rows) if row.article_version != asked.get(row.article_id)}
    return len(asked) if before.issuperset(asked) else 0


def _is_live(job: WebsiteJob, titles: Sequence[str]) -> Tuple[str, str, str, str]:
    facts = _facts(job) or {}
    where, link = ways_out.where(job, facts), _to_open(job)
    if len(titles) > 1 and _only_changes(job):
        whose, what, button = "Your changes are", f"The new versions of {len(titles)} articles are", "View your articles"
    elif len(titles) > 1:
        whose, what, button = "Your articles are", f"{len(titles)} articles are", "View your articles"
    elif titles and _only_changes(job):
        whose, what, button = "Your change is", f"The new version of {titles[0][:180]} is", "View article"
    elif titles:
        whose, what, button = "Your article is", f"{titles[0][:180]} is", "View article"
    else:
        whose, what, button = "Your articles page is", "It is", "View your articles page"
    if not job.result.get("opened", True):          # As far as their host or their code tells. We couldn't see it ourselves.
        return f"{whose} published", f"{what} in your website's code. {not_seen(facts, where)}", button, link
    return f"{whose} live!", f"{what} now on {where}.", button, link


def _to_open(job: WebsiteJob) -> str:
    """The page that this job is about, and no older copy of it."""
    link, links, rows = str(job.result.get("link") or ""), job.result.get("links") or {}, _changes(job)
    row = next((row for row in rows if link and links.get(str(row.pk)) == link), None)
    return to_open(link, row, rows) if row else link


def _changes(job: WebsiteJob) -> List[WebsiteChange]:
    return list(WebsiteChange.objects.filter(connection_id=job.connection_id).defer("contents", "checked"))


def _facts(job: WebsiteJob) -> Optional[Dict[str, Any]]:
    return WebsiteSetup.objects.filter(pk=job.connection_id).values_list("facts", flat=True).first()


def _host(job: WebsiteJob) -> str:
    facts = _facts(job)
    return older.host_of(job.connection) if facts is None else str(facts.get("host") or "")
