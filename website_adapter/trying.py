"""A finished article on a copy of the founder's website, before anybody presses Publish.

It shows how the article looks there, and finds what doesn't fit while there is time to mend it. A press on Publish puts
online exactly what was tried, as long as it is the same day and their code has not changed since.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, Mapping, Optional

from django.db import transaction
from django.utils import timezone

from . import files, queue
from .models import WebsiteChange, WebsiteJob
from .publishing import Website, day_of
from .state import GETTING_READY, READY, state_of

_LATELY = timedelta(minutes=3)


@transaction.atomic
def start(connection, package: Mapping[str, Any], user=None) -> Optional[WebsiteJob]:
    """Ask for it. The job, also when it is on its way already. None when there is nothing to try: the website isn't ready,
    this version was tried or is live, or the article is just being published or taken out."""
    article, version = str(package["article_id"]), str(package["version"])
    name = queue.of_article(article, version)
    queue.lock(connection.pk)
    website = Website(connection.organization, locked=True)
    if website.connection != connection or website.standing["state"] != READY or website.is_live(name) or _tried(connection, article, version):
        return None
    same = [job for job in website.jobs if article in map(queue.id_in, job.about) and not queue.is_ending(job)]
    if any(job.kind != WebsiteJob.CHECK for job in same):
        return None
    for job in same:
        if name not in job.about:
            queue.stop(job)             # An older version, that nobody will publish.
    today = day_of(connection.organization)         # The one a press of today will ask for, so nothing has to be built again for it.
    return queue.ask(connection, WebsiteJob.CHECK, about=[name], user=user, request={
        "articles": [{**package, "date": today}], "live": website.packages_on([article])})


def seen(connection, article_id: str, version: str) -> Optional[Dict[str, Any]]:
    """What came of it: where the article will be, pictures of it there, and what somebody who looked at it remarked."""
    row = _tried(connection, article_id, version)
    if row is None:
        return None
    return {"address": next(iter(row.made.get("addresses") or ()), ""), "pictures": files.shown(row.checked.get("pictures") or ()),
            "remarks": row.checked.get("remarks") or []}


def _tried(connection, article_id: str, version: str) -> Optional[WebsiteChange]:
    there = WebsiteChange.objects.filter(connection=connection, article_id=article_id, article_version=version, checked__passed=True)
    return there.exclude(state__in=(WebsiteChange.DROPPED, WebsiteChange.TAKEN_BACK)).defer("contents").order_by("number").last()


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
