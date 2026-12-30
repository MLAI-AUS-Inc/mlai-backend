"""A website that was connected before there was this app.

Nobody wrote down then what MLAI changed in the code. A worker finds it in the history of the repository, starting from
what the older tables know, and puts it on the list of changes. From then on it is like any other website. That happens
when its owner gets it ready here, which is one press, and when they leave or take articles off before that. Until one
of these there is no record of it here. What counts as ours is content-factory's decision 2026-12-23-older-websites.
"""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
import re
from typing import Any, Collection, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, TYPE_CHECKING
from urllib.parse import urlsplit

from django.db.models import Q
from django.utils import timezone

from content_factory.article_placements import ACTION, archive_records, retained_placements
from content_factory.models import ArticlePublishStatus, ComponentMapping, GeneratedComponent, OrganizationContentConfig, WebsiteDesignSnapshot, WrittenArticle
from content_factory.website_models import WebsiteConnection, WebsiteConnectionOperation, WebsiteConnectionTarget, WebsiteRepositoryMutation

from . import on_new_path, queue
from .changes import what_is_on
from .models import WebsiteChange, WebsiteJob, WebsiteSetup

if TYPE_CHECKING:
    from .publishing import Website

#: How long it counts that a worker has looked: until another one looks, and until nobody goes by it any more.
_FRESH, _OLD = timedelta(minutes=15), timedelta(hours=1)
_PULL_REQUEST = re.compile(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)")
_TAKES_OFF = (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT)
#: What the older setup saved about the code of a website, in the settings of its startup.
_SAVED = ("article_template", "design_guide", "resource_prompt", "scan_summary", "tech_stack", "installed_packages", "repo_execution_contract",
          "build_healing_hints", "article_system", "article_system_setup_cache", "scan_artifact_cache", "framework_component_specs", "last_scanned_sha",
          "last_scanned_at", "scan_request_fingerprint", "publish_targets", "default_publish_target_id", "visual_context", "renderer_style_profile",
          "reference_screenshots", "directory_style_feedback", "articles_scaffolded", "articles_scaffold_pr_url", "articles_scaffold_preview_url")


def leaves_here(connection) -> bool:
    """Whether this is a website from before this app that its owner can leave, or left, by the ways out of this app."""
    if connection is None or on_new_path(connection):
        return False
    if connection.state == WebsiteConnection.State.DISCONNECTED:
        return WebsiteJob.objects.filter(connection=connection, kind=WebsiteJob.DISCONNECT, state=WebsiteJob.DONE).exists()
    return True


def begins_here(connection) -> bool:
    """Whether this is a website from before this app, which its owner gets ready here with one press."""
    there = connection is not None and connection.state in (WebsiteConnection.State.CONNECTED, WebsiteConnection.State.PAUSED)
    return there and not on_new_path(connection)


def forget_setup(config) -> None:
    """What the older setup saved about the code of a website goes when that website begins here, and when another one takes its
    place. The writer still reads it, and would go by code that isn't there any more."""
    from .trips import KEY, PENDING
    # A website reset discards old detector output, never another member's handoff.
    system = OrganizationContentConfig.objects.select_for_update().values_list("article_system", flat=True).get(pk=config.pk) or {}
    for name in _SAVED:
        setattr(config, name, config._meta.get_field(name).get_default())
    if KEY in system:
        config.article_system = {KEY: system[KEY], PENDING: system.get(PENDING, {})}
    config.article_path_pattern = config.registry_path = ""             # Their defaults are places in MLAI's own code.
    config.save(update_fields=[*_SAVED, "article_path_pattern", "registry_path", "updated_at"])
    for saved in (GeneratedComponent, ComponentMapping):
        saved.objects.filter(organization=config.organization_id).delete()
    WebsiteDesignSnapshot.objects.filter(organization=config.organization_id, is_active=True).update(is_active=False, status="superseded")


def may_hold_ours(connection, rows: Sequence[WebsiteChange] = ()) -> bool:
    """Whether something of ours may be in the code of a website from before that isn't on its list of changes (``rows``): the
    setup once found a place for articles, which stays written down, or an article of ours reached it."""
    if not rows and connection.targets.exists():
        return True
    known = {row.article_id for row in rows if row.article_id}.union(_elsewhere(connection))
    return published([connection.organization_id]).exclude(pk__in=known).exists()


def published(organizations):
    """The articles of these startups that reached the code of a website the older way."""
    return WrittenArticle.objects.filter(organization__in=organizations, publish_status__in=(ArticlePublishStatus.MERGED, ArticlePublishStatus.LIVE))


def is_unseen(connection, facts: Mapping[str, Any], rows: Sequence[WebsiteChange]) -> bool:
    """Whether nobody has looked yet what of ours is in the code of a website from before that begins here. Its connect job
    does that first, and then knows who hosts it."""
    return "host" not in facts and may_hold_ours(connection, rows)


# --- what of ours is in their code ---------------------------------------------------------------------------------

def is_known(website: "Website") -> bool:
    """Whether we can say which pages would stop working."""
    since = _since(website)
    return since is not None and since < _OLD


def look(website: "Website", user) -> Optional[WebsiteJob]:
    """Have a worker look, unless one just did. Gives the job that the founder has to wait for, while nobody can say yet
    what is there. It changes nothing in their code. A job that connects the website looks too, before anything else."""
    since, known = _since(website), is_known(website)
    if website.connection.state == WebsiteConnection.State.DISCONNECTED or since is not None and since < _FRESH:
        return None
    looks = (job for job in reversed(website.jobs) if queue.LOOK_BACK in job.about or job.kind == WebsiteJob.CONNECT)
    job = next((job for job in looks if not queue.is_ending(job)), None)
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

def look_back(job: WebsiteJob, connection: WebsiteConnection, setup: Optional[WebsiteSetup], rows: Sequence[WebsiteChange]) -> Dict[str, Any]:
    """What to add to the request of a job, so that it finds what was changed before there was a list. That is for every job on
    an older website until one has looked, and for each that connects one: a setup that never finished may have been merged,
    and nobody wrote that down. Where the older app never was, it costs one question to GitHub. What the founder asked for
    before the website came here is done as they read it then."""
    looks = setup is None or job.kind == WebsiteJob.CONNECT or job.created_at < setup.created_at or is_unseen(connection, setup.facts, rows)
    return {"look_back": _what_we_know(connection)} if looks else {}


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
    articles = []
    for article in WrittenArticle.objects.filter(organization=connection.organization_id).exclude(pk__in=_elsewhere(connection)):
        repository, number = _pull_request(article.pr_url or "") or ("", 0)
        if not repository or repository in names:
            articles.append({"article_id": str(article.pk), "title": article.title, "slug": article.slug, "date": _day(article),
                             "address": _address(article, connection), "pull_requests": [number] if number else []})
    return {"website": str(connection.pk), "articles_at": _articles_at(ever, [each["address"] for each in articles]), "articles": articles,
            "pull_requests": sorted({number for _, number in pulls}.union(*(each["pull_requests"] for each in articles)))}


def _elsewhere(connection: WebsiteConnection) -> List[str]:
    """The articles that went to another website of theirs."""
    placed = retained_placements(connection.organization_id)
    return [each for each, there in placed.items() if there.get("repositoryId") != str(connection.repository_id)]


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
