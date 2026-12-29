"""A finished article on a copy of the founder's website, before anybody presses Publish.

It shows how the article looks there, and finds what doesn't fit while there is time to mend it. A press on Publish puts
online exactly what was tried, as long as it is the same day and their code has not changed since.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Mapping, Optional

from django.db import transaction
from django.utils import timezone

from . import directory_jobs, directory_previews, files, presentation, queue, shown
from .models import WebsiteChange, WebsiteJob
from .publishing import Website, day_of
from .state import GETTING_READY, READY, state_of
from .words import said

_LATELY = timedelta(minutes=3)


@transaction.atomic
def start(connection, package: Mapping[str, Any], user=None) -> Optional[WebsiteJob]:
    """Ask for it. The job, also when it is on its way already. None when there is nothing to try: the website isn't ready,
    this version was tried or is live, or the article is just being published or taken out. One that was tried before pages
    were kept is tried again, because its founder wants to open them."""
    article, version = str(package["article_id"]), str(package["version"])
    name = queue.of_article(article, version)
    queue.lock(connection.pk)
    website = Website(connection.organization, locked=True)
    if (website.connection != connection or website.standing["state"] != READY or website.is_live(name)
            or not presentation.matches(package, website.connection, website.record)):
        return None
    command = {}
    if directory_jobs.protected(website.record):
        from .directory_contract import usable

        _, proposal, rev = directory_jobs.current(website)
        data = directory_jobs.state(website.record)
        if (not proposal or data.get("pending") or proposal.get("blockedStep")
                or any(job.kind == WebsiteJob.PUBLISH for job in website.jobs)):
            return None
        if any(usable(item) for check in directory_previews.checks(website, rev, [article])
               for item in directory_previews.views(check, rev, real=True)):
            return None
        command["directory_v1"] = directory_jobs.envelope(website.connection, rev, "check", proposal=proposal, articleId=article,
            version=version, confirmed=data.get("confirmed", {}).get("revision") == rev,
            baseRelease=data.get("lastVerified", {}).get("releaseId"))
    tried = _tried(connection, article, version)
    if not command and _pages(tried) is not None and ("presentation" not in package or presentation.proved_change(tried, package["presentation"]["schema"])):
        return None
    same = [job for job in website.jobs if article in map(queue.id_in, job.about) and not queue.is_ending(job)]
    if any(job.kind != WebsiteJob.CHECK for job in same):
        return None
    for job in same:
        if name not in job.about:
            queue.stop(job)             # An older version, that nobody will publish.
    today = day_of(connection.organization)         # The one a press of today will ask for, so nothing has to be built again for it.
    return queue.ask(connection, WebsiteJob.CHECK, about=[name], user=user, request={
        **command, "articles": [{**package, "date": today}], "live": website.packages_on([article])})


def seen(connection, article_id: str, version: str) -> Dict[str, Any]:
    """How far that is for an article. ``state`` is ``done`` once this version was tried or published, ``working`` while a
    worker has it or it waits for one, ``step`` what is happening, and ``waiting`` when something is in the way, which
    ``words`` say. Empty when nobody asked. ``minutes`` is about how long it still waits behind other websites, ``tomorrow``
    the time until it is tried when we can't do more today, and ``publishing`` says that a founder pressed Publish for this
    version, so it isn't only tried.

    The rest is what the newest try of this article showed, which ``version`` names: ``at`` what time, where the article will
    be, its page and the articles page as they were built, pictures of them, and what somebody who looked at them remarked.
    ``in_code`` says that this very version is in the founder's code, and ``live`` is the address of its page once a visitor
    found it there. ``website`` says where that stands, in ``state`` and ``words``, and where its ``home`` page and its
    articles page are."""
    website, name = Website(connection.organization), queue.of_article(article_id, version)
    now, before = _tried(connection, article_id, version), _of(connection, article_id).filter(checked__has_key="pages").exclude(checked__pages=[]).last()
    job = next((job for job in reversed(website.jobs) if name in job.about and not queue.is_ending(job)), None)
    row = now if _pages(now) else before or now
    guarded = directory_jobs.protected(website.record)
    kept = []
    if guarded:
        _, proposal, rev = directory_jobs.current(website)
        checks = directory_previews.checks(website, rev, [article_id]) if proposal and not directory_jobs.state(website.record).get("pending") else []
        if not checks or not now or str(now.pk) != checks[0].result["directory"].get("entry"):
            row = None  # A plain article can still be read, but never borrow older website images.
        else:
            row = now
            directory_previews.views(checks[0], rev, real=True, kept_pages=kept)
    else:
        kept = _pages(row) or []
    there = website.newest(article_id) if website.is_live(name) else None
    stopped = said(job.problem, host=website.host, link=job.link)["words"] if job and job.problem else ""
    found = row.checked if row else {}
    return {"state": "waiting" if stopped else "working" if job else "done" if now or there else "", "words": stopped,
            "step": job.step if job and not stopped else "", "minutes": queue.minutes_in_line(job) if job and not stopped else 0,
            "tomorrow": queue.begins_tomorrow(job) if job and not stopped else "",
            "publishing": bool(job) and job.kind == WebsiteJob.PUBLISH, "version": row.article_version if row else "", "at": str(found.get("at") or ""),
            "address": next(iter(row.made.get("addresses") or ()), "") if row else "", "pages": kept,
            "pictures": [] if guarded else files.shown(found.get("pictures") or ()), "remarks": found.get("remarks") or [],
            "in_code": there is not None,
            "live": website.address(there) if there and directory_jobs.visible(website, there) and shown._was_there(there) else "",
            "website": {**{name: website.standing[name] for name in ("state", "words")}, **place_of(website)}}


def place_of(website: Website) -> Dict[str, str]:
    """Where a website and its articles page are, for who shows a page of it."""
    return {"home": website.site, "articles_at": str(website.facts.get("articles_at") or "")}


def _pages(row: Optional[WebsiteChange]) -> Optional[List[Dict[str, str]]]:
    """The pages that were kept of a try, or None when it was one of the time before we kept any."""
    return row.checked.get("pages") if row else None


def _of(connection, article_id: str):
    return WebsiteChange.objects.filter(connection=connection, article_id=article_id, checked__passed=True).defer("contents").order_by("number")


def _tried(connection, article_id: str, version: str) -> Optional[WebsiteChange]:
    there = _of(connection, article_id).filter(article_version=version)
    return there.exclude(state__in=(WebsiteChange.DROPPED, WebsiteChange.TAKEN_BACK)).last()


# --- their website has another design ------------------------------------------------------------------------------

@transaction.atomic
def renew_look(connection) -> bool:
    """Somebody reads an article, or will soon. Have a worker see whether the founder changed their code since we kept how an
    article looks there, unless one just did. It costs nothing, and everything that a founder pressed goes first. True for as
    long as nobody knows yet, also while the website is only being prepared."""
    previews = WebsiteJob.objects.filter(connection=connection, about__contains=[queue.PREVIEW])
    last = previews.defer("saved", "request").order_by("-created_at").first()
    if last and last.updated_at > timezone.now() - _LATELY:
        return last.state not in queue.ENDED and not last.problem
    state = state_of(connection)["state"]
    if state != READY:
        return state == GETTING_READY
    if last and last.state == WebsiteJob.NEEDS_US:
        queue.again(last)
    else:
        previews.filter(state__in=queue.ENDED).delete()         # Only the last one says something.
        queue.ask(connection, WebsiteJob.CHECK, about=[queue.PREVIEW], request={"preview": True})
    return True
