"""A founder's press on one of the ways out: take one article off their website, take all of them off, or disconnect with
the articles left there or taken out.

Each is one press, after a line that says how many pages stop working, and one job in the queue before it is answered.
``ways_out.py`` says what the screens make of it. How the work is done, and what stays because it is the founder's own, is
content-factory's decision 2026-12-23-leaving.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from functools import reduce
import logging
from operator import or_
from typing import Any, Collection, Dict, List, Mapping, Optional, Set

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from founder_tools.services import user_may_use_organization

from . import by_yourself, ending, older, publishing, queue, ways_out
from .changes import what_is_on
from .models import WebsiteChange, WebsiteJob
from .publishing import may_publish
from .shown import STAY, is_out
from .ways_out import KEEP, REMOVE_ALL, REMOVE_ARTICLE, TAKE_OUT

logger = logging.getLogger(__name__)

PRESSES = (REMOVE_ARTICLE, REMOVE_ALL, KEEP, TAKE_OUT, STAY)
NOT_YOURS = "Ask the owner of your startup to do this."
_NOBODY_CAME = timedelta(minutes=10)            # Then whoever keeps the articles is disconnected without a worker.
_HERE = "mlai-backend"                          # Who did that work.


class CantLeave(Exception):
    """Nothing was done. ``words`` are what the founder reads."""

    def __init__(self, words: str, status: int = 409) -> None:
        super().__init__(words)
        self.words, self.status = words, status


def read(organization, user, *, article: str = "") -> Dict[str, Any]:
    """The ways out of a startup's website that this person may take, or the one for an ``article``, and how far the last
    press is. ``here`` is no for an older website whose owner doesn't leave it this way yet."""
    website = _website(organization, user)
    if website.connection:
        queue.founder_is_back(website.connection)
    owner, titles, now = user_may_use_organization(user, organization), _titles(organization, website), ways_out.now(website, article)
    may_take_it_off = bool(article) and may_publish(user, organization)
    if website.older and now is None and (owner or may_take_it_off) and (look := older.look(website, user)):
        now, may_take_it_off = ways_out.looking(website, look), False
    ways = ways_out.everything(website, titles) if owner and ways_out.can_choose(website) else []
    one = may_take_it_off and ways_out.can_choose(website, article)
    if now and not owner and not (one or now["does"] == REMOVE_ARTICLE and may_take_it_off):
        now = {**now, "buttons": []}
    return {"here": website.known or website.older, "website": {**website.standing, "host": website.host},
            "ways": [way for way in ways if not now or way["does"] != now["does"]], "article": ways_out.article(website, article, titles) if one else None,
            "now": now, "last": ways_out.last(website) if owner and now is None else None, "pollAfterMs": ways_out.ask_again_in(now)}


def _website(organization, user, *, locked: bool = False) -> publishing.Website:
    website = publishing.Website(organization, locked=locked, older=older.leaves_here(publishing.connection_of(organization)))
    if website.older:
        website.host = older.host_of(website.connection)
    return website


def by_hand(organization, user) -> str:
    """How to take everything out without us. Empty when nothing of ours is there."""
    if not user_may_use_organization(user, organization):
        raise CantLeave(NOT_YOURS, 403)
    return by_yourself.said(_website(organization, user))


def press(organization, user, *, does: str, article: str = "", pages: Optional[int] = None) -> None:
    """Take this way out. ``pages`` is how many would stop working when the founder looked."""
    owner = user_may_use_organization(user, organization)
    if does not in (REMOVE_ARTICLE, STAY):
        article = ""            # The screen of one article has the other ways out as well.
    if not owner and not (article and may_publish(user, organization)):
        raise CantLeave(NOT_YOURS, 403)
    with transaction.atomic():
        if connection := publishing.connection_of(organization):
            queue.lock(connection.pk)
        website = _website(organization, user, locked=True)
        if does == STAY:
            _stay(website, article, user, owner=owner)
        elif not _is_on_its_way(website, does, article, user):
            _ask(website, does, article, pages, user)


def _ask(website: publishing.Website, does: str, article: str, pages: Optional[int], user) -> None:
    disconnects = does in (KEEP, TAKE_OUT)
    leaving = ways_out.leaving_job(website)
    if leaving and leaving.kind == WebsiteJob.DISCONNECT and not disconnects:
        raise CantLeave("Your website is being disconnected.")
    choices = ways_out.everything(website, {})
    if not choices:
        raise CantLeave("Your website isn't connected.")
    if website.older and does != KEEP and not older.is_known(website):
        raise CantLeave("We are still finding what MLAI added to your website. Look again in a minute.")
    way = ways_out.article(website, article, {}) if does == REMOVE_ARTICLE else next((way for way in choices if way["does"] == does), None)
    if way is None:
        raise CantLeave("This article isn't on your website." if does == REMOVE_ARTICLE else "Nothing from MLAI is on your website.")
    if pages is not None and pages != way["pages"]:
        raise CantLeave("Something on your website changed since you looked. Look at it once more.")
    articles = {row.article_id for row in ways_out.going(website, article, disconnects=disconnects).articles}
    if disconnects:             # This ends all other work there by itself.
        kind, about, asked = WebsiteJob.DISCONNECT, [queue.KEEP if does == KEEP else queue.TAKE_OUT], {"keep_articles": does == KEEP}
    else:
        articles |= _make_way(website, articles, everything=does == REMOVE_ALL)
        kind, about, asked = WebsiteJob.REMOVE, [*map(queue.of_leaving, sorted(articles))], {}
        if does == REMOVE_ALL:
            about, asked = [*about, "setup"], {"all": True}
    queue.ask(website.connection, kind, about=about, user=user, request={
        **asked, "articles": _as_published(website, articles) if does != KEEP else [], "pressed": _pressed(user)})


def _pressed(user) -> Dict[str, Any]:
    return {"by": user.pk, "at": timezone.now().isoformat()}


def _is_on_its_way(website: publishing.Website, does: str, article: str, user) -> bool:
    """Pressing twice does it once. One that waits for somebody has another go, and one that was called off begins anew."""
    job = ways_out.leaving_job(website, article if does == REMOVE_ARTICLE else "")
    if job is None or ways_out.does(job) != does and not (does == REMOVE_ARTICLE and job.kind == WebsiteJob.REMOVE):
        return False
    if job.request.get("stay"):
        queue.stop(job)
        website.jobs.remove(job)
        return False
    if job.problem:
        queue.again(job, request={"pressed": _pressed(user)}, user=user)
    return True


def _stay(website: publishing.Website, article: str, user, *, owner: bool) -> None:
    """Leave everything as it is after all, or this one ``article`` of several. A worker takes back what is at GitHub."""
    job = ways_out.leaving_job(website, article)
    if job is None:
        raise CantLeave("This has ended already.")
    if not owner and ways_out.does(job) != REMOVE_ARTICLE:
        raise CantLeave(NOT_YOURS, 403)
    if is_out(job):
        raise CantLeave("It is out of your code already. You can publish your articles again.")
    others = [name for name in job.about if article and job.kind == WebsiteJob.REMOVE and name not in ("setup", queue.of_leaving(article))]
    if others or ways_out.does(job) == KEEP or job.state == WebsiteJob.QUEUED and not job.step:
        queue.stop(job)                 # Nothing of it is at GitHub, or the next job takes that back.
        if others:
            queue.ask(website.connection, WebsiteJob.REMOVE, about=others, user=user, request={
                "articles": [each for each in job.request.get("articles") or () if each["article_id"] != article], "pressed": job.request.get("pressed") or {}})
    elif job.problem:
        queue.again(job, request={"stay": True}, user=user, step="Leaving your website as it is")
    else:
        raise CantLeave("We are working on it right now. Look again in a minute.")


def _make_way(website: publishing.Website, articles: Set[str], *, everything: bool) -> Set[str]:
    """End what the removal replaces, and give the articles of another one that goes with it: a removal nobody began with,
    or one that waits for the founder, because then they have one thing to do and not two. An article that is still on its
    way to the website doesn't go there, and what else was published with it does. A check of another one waits."""
    also: Set[str] = set()
    for job in website.jobs:
        if queue.is_ending(job) or job.kind not in (WebsiteJob.REMOVE, WebsiteJob.PUBLISH, WebsiteJob.CHECK):
            continue
        its = {queue.id_in(name) for name in job.about} - {"setup"}
        if job.kind == WebsiteJob.REMOVE:
            if not is_out(job) and (job.problem or not job.step):
                queue.stop(job)
                also |= {each for each in its if website.newest(each)}
        elif not everything and its.isdisjoint(articles):
            if job.kind == WebsiteJob.CHECK and job.state == WebsiteJob.WORKING:
                queue.stop(job, for_now=True)
        elif queue.THERE_AGAIN in job.about:
            publishing.let_go(job)
        elif job.kind == WebsiteJob.PUBLISH and any(map(website.is_live, job.about)):
            if job.problem:
                queue.stop(job)         # It is in their code. Whatever it waits for, nobody needs that any more.
        else:
            queue.stop(job)
            if job.kind == WebsiteJob.PUBLISH and not everything:
                _publish_the_rest(website, job, articles)
    return also


def _publish_the_rest(website: publishing.Website, job: WebsiteJob, without: Collection[str]) -> None:
    if "directory_v1" in job.request:
        return  # An exact release cannot be split by a concurrent removal.
    packages = [package for package in job.request.get("articles") or () if package["article_id"] not in without]
    if packages:
        queue.ask(website.connection, WebsiteJob.PUBLISH, about=[name for name in job.about if queue.id_in(name) not in without],
                  request={**job.request, "articles": packages}, user=job.asked_by)


# --- what the articles are called -----------------------------------------------------------------------------------

def _as_published(website: publishing.Website, articles: Collection[str], *, exact=False) -> List[Dict[str, str]]:
    """Each with the title and the day it carries on the website, which may be older ones than here."""
    versions = {row.article_id: row.article_version for row in website.on if row.article_id in articles}
    found: Dict[str, Mapping[str, Any]] = {}
    with_these = reduce(or_, (Q(about__contains=[queue.of_article(each, version)]) for each, version in versions.items()), Q(pk=None))
    for job in WebsiteJob.objects.filter(with_these, connection=website.connection, kind=WebsiteJob.PUBLISH, state=WebsiteJob.DONE).only("request").iterator(20):
        found.update({package["article_id"]: _about(package) for package in job.request.get("articles") or ()
                      if versions.get(package.get("article_id"), "") == package.get("version")})
    missing = versions.keys() - found.keys()
    if exact:
        found = {**older.titles(website.connection.organization, missing), **found} if missing else found
    else:
        found = {**_as_written(website.connection.organization, missing), **found}
    return [{"article_id": each, **found.get(each, {})} for each in sorted(versions)]


def _titles(organization, website: publishing.Website) -> Dict[str, str]:
    from .directory_jobs import current, protected

    articles = {row.article_id for row in website.on if row.article_id}
    if website.on and protected(website.record):
        # A new private title must not replace the public one in a removal decision.
        titles = {item["article_id"]: item.get("title", "") for item in _as_published(website, articles, exact=True)}
        _, proposal, _ = current(website)
        if any(str(row.pk) == proposal.get("setupId") for row in website.on):
            titles[""] = str(proposal.get("destination", {}).get("title") or "")[:120]
        return titles
    return {each: about["title"] for each, about in _as_written(organization, articles).items()}


def _as_written(organization, articles: Collection[str]) -> Dict[str, Mapping[str, str]]:
    """The same, as they are here now. One that was deleted here is missing."""
    written = publishing._written() if articles else None
    here = {str(article.pk): _about(written.package_of(article)) for article in written.of(organization).filter(pk__in=list(articles))} if written else {}
    return {**older.titles(organization, set(articles) - here.keys()), **here}


def _about(package: Mapping[str, Any]) -> Dict[str, str]:
    return {"title": str(package.get("title") or ""), "date": str(package.get("date") or "")}


# --- every minute ---------------------------------------------------------------------------------------------------

def sweep(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Whoever leaves and keeps their articles needs nobody for that. When no worker comes, they are disconnected without.
    The pictures of websites that were left are deleted here too. ``tell.sweep`` calls this first."""
    late, ended = (now or timezone.now()) - _NOBODY_CAME, 0
    waiting = WebsiteJob.objects.filter(kind=WebsiteJob.DISCONNECT, about__contains=[queue.KEEP], created_at__lt=late).exclude(state__in=queue.ENDED)
    for job in waiting.select_related("connection__organization").defer("saved")[:20]:
        try:
            if queue.take(job.pk, _HERE):
                rows = WebsiteChange.objects.filter(connection=job.connection).defer("contents", "checked")
                kept = ways_out.articles_of(what_is_on(rows))
                queue.finish(job.pk, _HERE, {"state": WebsiteJob.DONE, "result": {"kept": len(kept)}})
                ended += 1
        except Exception:
            logger.exception("website_not_disconnected job=%s", job.pk)
    try:
        ending.tidy_up()
    except Exception:
        logger.exception("website_pictures_not_deleted")            # The next minute tries again.
    return {"status": "completed", "ended": ended}
