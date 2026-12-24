"""A website that was connected before there was this app, when its owner leaves or takes articles off.

Nobody wrote down then what MLAI changed in the code. A worker finds it in the history of the repository, starting from
what the older tables know, and puts it on the list of changes. From then on the ways out are the same as for any other
website. That is all that this app does with it: there is no record of it here, and the older code goes on looking after
it. What counts as ours is content-factory's decision 2026-12-23-older-websites.
"""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
import re
from typing import Any, Collection, Dict, Iterable, List, Optional, Set, Tuple, TYPE_CHECKING
from urllib.parse import urlsplit

from django.db.models import Q
from django.utils import timezone

from content_factory.models import ArticlePublishStatus, OrganizationContentConfig, WrittenArticle
from content_factory.website_lifecycle import removal_in_progress
from content_factory.website_models import WebsiteConnection, WebsiteConnectionOperation, WebsiteConnectionTarget, WebsiteRepositoryMutation
from content_factory.website_removal_manifest import ACTION, archive_records
from content_factory.website_reset import retained_placements

from . import is_leaving, new_path_open, on_new_path, queue
from .changes import what_is_on
from .models import WebsiteChange, WebsiteJob

if TYPE_CHECKING:
    from .publishing import Website

#: How long it counts that a worker has looked: until another one looks, and until nobody goes by it any more.
_FRESH, _OLD = timedelta(minutes=15), timedelta(hours=1)
_PULL_REQUEST = re.compile(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)")
_TAKES_OFF = (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT)


def leaves_here(connection, user) -> bool:
    """Whether the owner of an older website takes the ways out of this app: once new websites come here, and while one of
    them is on its way. What began in the older code ends there."""
    if connection is None or on_new_path(connection):
        return False
    ours = WebsiteJob.objects.filter(connection=connection, kind__in=_TAKES_OFF)
    if connection.state == WebsiteConnection.State.DISCONNECTED:
        return ours.filter(kind=WebsiteJob.DISCONNECT, state=WebsiteJob.DONE).exists()
    return new_path_open(user) and not removal_in_progress(connection) or ours.exclude(state__in=queue.ENDED).exists()


def never_ready(connection) -> bool:
    """Whether the older setup of a website never found a place for articles, and no article of ours reached it. Once it had
    found one, that stays written down. Its owner begins here, as with a new website, unless they are about to leave."""
    if not isinstance(connection, WebsiteConnection) or connection._state.adding or on_new_path(connection):
        return False
    if removal_in_progress(connection) or is_leaving(connection) or connection.targets.exists():
        return False
    published = (ArticlePublishStatus.MERGED, ArticlePublishStatus.LIVE)
    return not WrittenArticle.objects.filter(organization=connection.organization_id, publish_status__in=published).exists()


# --- what of ours is in their code ---------------------------------------------------------------------------------

def is_known(website: "Website") -> bool:
    """Whether we can say which pages would stop working."""
    since = _since(website)
    return since is not None and since < _OLD


def look(website: "Website", user) -> Optional[WebsiteJob]:
    """Have a worker look, unless one just did. Gives the job that the founder has to wait for, while nobody can say yet
    what is there. It changes nothing in their code."""
    since, known = _since(website), is_known(website)
    if website.connection.state == WebsiteConnection.State.DISCONNECTED or since is not None and since < _FRESH:
        return None
    job = next((job for job in reversed(website.jobs) if queue.LOOK_BACK in job.about and not queue.is_ending(job)), None)
    try:
        if job is None:
            job = queue.ask(website.connection, WebsiteJob.CHECK, about=[queue.LOOK_BACK], user=user)
        elif job.problem == "our_machine" and job.updated_at < timezone.now() - _FRESH:
            queue.again(job)
            job.refresh_from_db()
    except queue.Leaving:
        return None
    return None if known else job


def _since(website: "Website") -> Optional[timedelta]:
    """How long ago a worker saw it. Each removal looks too, before it does anything."""
    looks = Q(kind=WebsiteJob.CHECK, about__contains=[queue.LOOK_BACK]) | Q(kind=WebsiteJob.REMOVE)
    ended = WebsiteJob.objects.filter(looks, connection=website.connection, state=WebsiteJob.DONE).order_by("-ended_at").values_list("ended_at", flat=True).first()
    return timezone.now() - ended if ended else None


def may_have_checks(job: WebsiteJob) -> bool:
    """Whether a job may have to take out a check of ours that GitHub runs. The older setup added one to some websites."""
    return job.kind in _TAKES_OFF and WebsiteChange.objects.filter(connection=job.connection_id, imported=True).exists()


def host_of(connection) -> str:
    """Who serves it, as a worker saw while it took something off. That is kept with the job, because there is no record."""
    jobs = WebsiteJob.objects.filter(connection=connection, saved__setup__facts__has_key="host").order_by("-created_at")
    return str(jobs.values_list("saved__setup__facts__host", flat=True).first() or "")


# --- what a worker starts from --------------------------------------------------------------------------------------

def look_back(job: WebsiteJob, connection: WebsiteConnection, *, has_record: bool) -> Dict[str, Any]:
    """What to add to the request of a job, so that it finds what was changed before there was a list. That is for every job on
    an older website, and for each that connects one: a setup that never finished may have been merged, and nobody wrote that
    down. Where the older app never was, it costs one question to GitHub."""
    return {"look_back": _what_we_know(connection)} if not has_record or job.kind == WebsiteJob.CONNECT else {}


def _what_we_know(connection: WebsiteConnection) -> Dict[str, Any]:
    """Our articles and the pull requests of ours in this repository, as the older tables have them. An article that went to
    another website is left out."""
    same = Q(pk=connection.pk) | Q(github_repo__iexact=connection.github_repo, repository_id=None)
    if connection.repository_id:
        same |= Q(repository_id=connection.repository_id)
    ever = WebsiteConnection.objects.filter(same, organization=connection.organization_id)
    changed = WebsiteRepositoryMutation.objects.filter(connection__in=ever).exclude(pr_url="").values_list("pr_url", flat=True).distinct()
    pulls = [found for each in changed if (found := _pull_request(each))]
    names = {connection.github_repo.lower(), *(repository for repository, _ in pulls)}        # It may have had another name.
    placed = retained_placements(connection.organization_id)
    elsewhere = [each for each, there in placed.items() if there.get("repositoryId") != str(connection.repository_id)]
    articles = []
    for article in WrittenArticle.objects.filter(organization=connection.organization_id).exclude(pk__in=elsewhere):
        repository, number = _pull_request(article.pr_url or "") or ("", 0)
        if not repository or repository in names:
            articles.append({"article_id": str(article.pk), "title": article.title, "slug": article.slug, "date": _day(article),
                             "address": _address(article, connection), "pull_requests": [number] if number else []})
    return {"website": str(connection.pk), "articles_at": _articles_at(ever, [each["address"] for each in articles]), "articles": articles,
            "pull_requests": sorted({number for _, number in pulls}.union(*(each["pull_requests"] for each in articles)))}


def _pull_request(link: str) -> Optional[Tuple[str, int]]:
    found = _PULL_REQUEST.match(link)
    return (found[1].lower(), int(found[2])) if found else None


def _articles_at(connections, addresses: Iterable[str]) -> str:
    """The address of the page that lists them. When nobody wrote it down, the place that most articles share."""
    known: List[Any] = []
    for contract in WebsiteConnectionTarget.objects.filter(connection__in=connections).order_by("-created_at").values_list("contract", flat=True)[:5]:
        known += [contract.get("route_path"), contract.get("public_path")]
    for setup in OrganizationContentConfig.objects.filter(website_connection__in=connections).values_list("article_system", flat=True):
        known += [(setup or {}).get("route_path"), (setup or {}).get("routePath")]
    places = Counter(address.rstrip("/").rpartition("/")[0] for address in addresses)
    return next((str(each) for each in (*known, *(place for place, _ in places.most_common(1))) if each and str(each).strip("/")), "")


def _address(article: WrittenArticle, connection: WebsiteConnection) -> str:
    """Its path on their website. The older tables may also have an address of ours, or of GitHub, for it."""
    theirs = {_host(connection.organization.domain), _host(connection.site_url)}
    for known in (article.live_url, article.canonical_url, article.canonical_path, article.article_url):
        found = urlsplit(known or "")
        if found.path.strip("/") and (not found.netloc or _host(known) in theirs):
            return found.path
    return ""


def _host(address: str) -> str:
    return urlsplit(address if "://" in address else f"//{address}").netloc.lower().removeprefix("www.")


def _day(article: WrittenArticle) -> str:
    return (article.published_at or article.pr_merged_at or article.created_at).date().isoformat()


# --- what they are called, and what the older code hears -----------------------------------------------------------

def titles(organization, articles: Collection[str]) -> Dict[str, Dict[str, str]]:
    """The title and the day of each of these that the older app wrote."""
    rows = WrittenArticle.objects.filter(organization=organization, pk__in=articles) if articles else ()
    return {str(article.pk): {"title": article.title, "date": _day(article)} for article in rows}


def follow(job: WebsiteJob) -> None:
    """The older app lists articles by what it knows itself. One that isn't on the website any more after this job goes to the
    articles that it keeps apart for that: one that was removed there leaves the same receipt. One that is on it again leaves it."""
    rows = list(WebsiteChange.objects.filter(connection=job.connection_id).defer("contents", "checked"))
    known, there = ({row.article_id for row in some if row.article_id} for some in ([row for row in rows if row.imported], what_is_on(rows)))
    if not known:
        return
    put_back(job.connection_id, known & there)
    gone: Set[str] = known - there
    if not gone:
        return
    connection = WebsiteConnection.objects.select_related("organization").get(pk=job.connection_id)
    articles = WrittenArticle.objects.filter(organization=connection.organization, pk__in=gone - archive_records(connection.organization).keys())
    runs = dict(connection.repository_mutations.exclude(pr_url="").exclude(run_id="").values_list("pr_url", "run_id"))
    selected = [{"id": str(article.pk), "title": article.title, "url": f"https://{connection.organization.domain}{_address(article, connection)}",
                 "paths": [_address(article, connection)], "content_path": article.content_path, "run_id": runs.get(article.pr_url, article.source_run_id),
                 "sourceRunId": article.source_run_id, "analytics_id": str(article.analytics_id), "pr_url": article.pr_url or "",
                 "revision": article.merge_commit_sha or article.on_main_commit_sha, "publish_status": article.publish_status} for article in articles]
    if selected:
        WebsiteConnectionOperation.objects.create(
            connection=connection, generation=connection.generation, idempotency_key=f"{connection.pk}:website-job:{job.pk}", action=ACTION, state="completed",
            payload={"scope": "article", "website_job": str(job.pk), "inventory": {"selected": selected}},
            receipt={"status": "completed", "scope": "article", "message": "Taken off your website."})


def put_back(connection_id, articles: Collection[str]) -> None:
    """Somebody undid that. So the receipt doesn't count any more, and the older app lists them as it did before."""
    for receipt in WebsiteConnectionOperation.objects.filter(connection=connection_id, action=ACTION, state="completed", payload__has_key="website_job"):
        if any(each["id"] in articles for each in receipt.payload["inventory"]["selected"]):
            receipt.state, receipt.receipt = "cancelled", {**receipt.receipt, "status": "cancelled", "message": "It is on your website again."}
            receipt.save(update_fields=["state", "receipt", "updated_at"])
