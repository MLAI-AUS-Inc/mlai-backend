"""A founder's press on Publish.

A press asks for exact versions: the articles as the founder saw them, and their articles page together with the first of
those. It is one job in the queue before it is answered, so nothing gets lost, and pressing twice finds the same job.
``shown.py`` says what the screens make of it.
"""
from __future__ import annotations

from datetime import date, timedelta
from functools import partial
import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.apps import apps
from django.db import transaction
from django.utils import timezone
from django.utils.functional import cached_property

from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from founder_tools.services import organization_owner_user_id
from founder_tools.startup_team import member_may_publish

from . import authority, destination, directory_jobs, directory_page, older as from_before, presentation, queue, shown
from .changes import what_is_on
from .models import WebsiteChange, WebsiteJob, WebsiteSetup
from .state import LEAVING, NEEDS_YOU, NOT_CONNECTED, READY, standing

logger = logging.getLogger(__name__)

_MOST_AT_ONCE = 50
_HOME = "Australia/Melbourne"           # Where most startups are.
NOT_THERE = "not_there"                 # Somebody published it, that has ended, and it isn't on the website: ``shown.ENDED``.


class CantPublish(Exception):
    """Nothing was published. ``words`` are what the founder reads."""

    def __init__(self, words: str, status: int = 409, *, code="review_required") -> None:
        super().__init__(words)
        self.words, self.status = words, status
        self.code = "permission_denied" if status == 403 else code


def may_publish(user, organization) -> bool:
    """The owner of a startup, and whoever of its team was given the right to publish. Asked again at every press."""
    if not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    if organization_owner_user_id(organization) == user.pk:
        return True
    try:
        return member_may_publish(user, organization) is True
    except Exception:
        logger.exception("publish_rights_unknown organization=%s", organization.pk)
        return False


def read(organization, user, *, only: Optional[Sequence[str]] = None, directory: bool = False) -> Dict[str, Any]:
    """Where the articles of a startup, or ``only`` some of them, stand on its website."""
    website = Website(organization)
    evidence = {}
    if website.connection:
        queue.founder_is_back(website.connection)
    may = may_publish(user, organization)
    protected = authority.protected(website.connection)
    page = None if protected and not directory_jobs.protected(website.record) else shown.articles_page(website, may=may)
    articles = {}
    for article in _articles(organization, only):
        entry = shown.article(website, str(article.pk), _written().version(article), not_ready=_written().not_ready(article), may=may)
        if directory and only:
            # The private return route names the selected saved draft, even
            # when an older version with a different title is already public.
            saved = _written().package_of(article)
            if saved["version"] == entry["version"]:
                entry["title"] = saved["title"]
        articles[str(article.pk)] = entry
    if protected and not directory_jobs.protected(website.record):
        status = directory_page.status(website, may=may)
        if status:
            page = directory_page.page_controls(status)
            evidence = {"directoryRevision": status["revision"], "pageStatus": status}
        directory_page.article_controls(website, articles, status)
    if directory_jobs.protected(website.record) and not directory:
        for entry in [page, *articles.values()]:
            if entry:
                for control in ("button", "other"):
                    if (entry.get(control) or {}).get("does") == "publish":
                        entry[control] = shown.button("Review website", "articles_page")
                        entry["words"] = "Open Website in the latest app to review this design before publishing."
    return {**evidence, "website": {**website.standing, "host": website.host}, "canPublish": may, "articlesPage": page, "articles": articles,
            "pollAfterMs": shown.ask_again_in(website, [page, *articles.values()])}


def press(organization, user, *, articles: Sequence[Mapping[str, str]], articles_page: str = "", day: str = "",
          company=None, body=None, directory_revision: str = ""):
    """Publish these versions of articles, each ``{"id", "version"}``, and the articles page when it isn't there yet.
    ``articles_page`` is the one the founder saw, and ``day`` the day on their screen, such as 2026-12-24. Without any
    article only that page is published."""
    if not may_publish(user, organization):
        raise CantPublish(shown.NOT_YOURS, 403)
    if len(articles) > _MOST_AT_ONCE:
        raise CantPublish(f"Publish at most {_MOST_AT_ONCE} articles at a time.", 400)
    # Legacy requests keep the original pre-transaction package path. A pinned
    # document (including a dissolved group) can't pass that path without review.
    reviewing = any("review" in each for each in articles) or bool(articles and authority.protected(connection_of(organization)))
    reviewing = reviewing or bool(body and any(k in body for k in ("directoryRevision", "intent", "previewId")))
    packages = {} if reviewing else _packages(organization, articles, day, user=user)
    with transaction.atomic():
        if reviewing and articles and (written := _written()):
            list(written.of(organization).order_by("pk").select_for_update(of=("self",)).filter(pk__in=[each["id"] for each in articles]))
        connection = connection_of(organization)
        if connection:
            queue.lock(connection.pk)
        website = Website(organization, locked=True)
        if website.connection != connection:
            raise CantPublish("Your website changed. Review the article before publishing again.")
        if not may_publish(user, organization):
            raise CantPublish(shown.NOT_YOURS, 403)
        directory_requested = body and (
            "intent" in body or "previewId" in body
            or ("directoryRevision" in body and not authority.protected(website.connection))
        )
        if directory_jobs.protected(website.record) or directory_requested:
            from . import directory
            if not company or not body or not body.get("directoryRevision"):
                raise CantPublish(directory._UPDATE)
            return directory.publish(website, user, company, body, articles, articles_page, day)
        if reviewing:
            packages = _packages(organization, articles, day, user=user, website=website)
        if website.standing["state"] != READY:
            raise CantPublish(shown.website_first(website)[1])
        if not authority.protected(website.connection) and website.brings_page and str(website.setup.pk) != articles_page:
            raise CantPublish("Your articles page changed since you looked. Look at it once more, then publish.")
        page = {queue.of_setup(website.setup.pk): None} if website.setup else {}
        plan, reviewed_page = {}, {}
        if authority.protected(website.connection):
            result = destination.review(website.connection, website.record)
            status = directory_page.status(website, may=True, evidence=result)
            if not status or status["id"] != articles_page or not directory_revision or directory_revision != result["revision"]:
                raise CantPublish(directory_page.CHANGED, code="page_changed")
            if not destination.fresh_grant(website.connection) or destination.blocker(website.connection, website.record):
                raise CantPublish(destination.BLOCKED, code="destination_pending")
            if not articles and not status["includesPage"]:
                raise CantPublish("This website already has an articles page. Publish your article instead.", code="existing_page")
            if status["state"] == "preview_unavailable":
                raise CantPublish(directory_page.MISSING, code="preview_unavailable")
            if not status["canPublish"] and status["state"] != "queued":
                raise CantPublish(status["words"], code="publication_pending")
            reviewed_page = {"id": articles_page, "stamp": directory_page.stamp(directory_page.current(website)), "new": status["includesPage"]}
            plan = destination.scope(website.connection, "publish", directory_revision, confirmed=result["confirmed"])
        _ask(website, packages if articles else page, page, {"by": user.pk, "at": timezone.now().isoformat()}, user,
             plan=plan, reviewed_page=reviewed_page)


def holds(organization, article_id: str) -> bool:
    """Whether an article is on the website of a startup, or on its way there or out of there. Then it can't just be deleted."""
    website = Website(organization)
    return not website.left and (website.newest(article_id) is not None or any(
        article_id in map(queue.id_in, job.about) for job in website.jobs if job.kind != WebsiteJob.CHECK))


def progress(organization, article) -> Optional[Dict[str, str]]:
    """How far an article is that somebody published, for a screen with room for one line of it: ``state`` is ``publishing``,
    ``live``, ``changed`` for private edits to an earlier public version, ``needs_you``, ``on_us``, or ``not_there``. ``words`` says why, and
    ``link`` opens its page. None while there is only a draft."""
    website, article_id = Website(organization), str(article.pk)
    now, live = shown.article(website, article_id, _written().version(article), not_ready="", may=True), website.newest(article_id)
    asked = [job for job in website.publishing() if article_id in map(queue.id_in, job.about)]
    state, words = now["state"], now["words"]
    if state == shown.CHANGED:
        if shown.waits(website, article_id):
            state, words = shown.on_its_way(website, asked[0])[:2]
        else:
            # A newer save does not supersede the public copy until a visitor
            # sees it. Never attach the address of an unconfirmed replacement.
            earlier = next((row for row in reversed(website.on) if row.article_id == article_id and row.article_version
                            and shown._was_there(row) and directory_jobs.visible(website, row)), None)
            if not earlier or website.left:
                return {"state": shown.PUBLISHING, "words": "The public pages still need checking.", "link": ""}
            return {"state": shown.LIVE if earlier.article_version == now["version"] else shown.CHANGED,
                    "words": words, "link": website.address(earlier)}
    if state not in (shown.PUBLISHING, shown.LIVE) and not (asked and state in (NEEDS_YOU, shown.ON_US)):
        return {"state": NOT_THERE, "words": words, "link": ""} if words in shown.ENDED.values() else None
    if live and not directory_jobs.visible(website, live):
        if state in (NEEDS_YOU, shown.ON_US):
            return {"state": state, "words": words, "link": ""}
        return {"state": shown.PUBLISHING, "words": "The public pages still need checking.", "link": ""}
    return {"state": state, "words": words, "link": website.address(live) if live else ""}


def _ask(website: "Website", asked: Dict[str, Any], page: Dict[str, Any], pressed: Mapping[str, Any], user, *, plan=None, reviewed_page=None) -> None:
    for job in website.publishing():
        if directory_jobs.is_design(job.request):
            raise CantPublish("Finish the current Articles release before requesting another one.")
        if found := asked.keys() & set(job.about):          # It is on its way already, in this very version.
            if plan and (job.request.get("directory_v1") != plan or job.request.get("reviewed_page") != reviewed_page
                         or job.asked_by_id != user.pk or not set(job.about) <= set(asked) | set(page)):
                raise CantPublish("A different change is already in progress. Check its status before publishing.")
            if job.problem:
                queue.again(job, request={"pressed": pressed}, user=user)
            asked = {name: package for name, package in asked.items() if name not in found}
    asked = {name: package for name, package in asked.items() if not website.is_live(name)}
    if asked:
        if plan and any(set(job.about) & (set(asked) | set(page)) and queue.THERE_AGAIN not in job.about
                        for job in website.publishing()):
            raise CantPublish("A different change is already in progress. Check its status before publishing.")
        if not plan:
            asked = {**_make_way(website, asked), **asked}
        else:
            from .connection_events import record
            record("release_requested", organization=website.connection.organization_id, user=user.pk,
                   target=plan["targetRevision"])
        queue.ask(website.connection, WebsiteJob.PUBLISH, about=sorted({**asked, **page}), user=user, request={
            "articles": [package for package in asked.values() if package], "setup": str(website.setup.pk) if website.setup else "",
            "pressed": pressed, **({"directory_v1": plan, "reviewed_page": reviewed_page} if plan else {})})


def _make_way(website: "Website", asked: Mapping[str, Any]) -> Dict[str, Any]:
    """End what the new job replaces, and give what is still wanted of it: a publish nobody began with, because both go
    better together, and one with an older version of the same article that isn't in yet. A check goes too, because a
    publish checks for itself. Only one that is just looking at this very version is waited for."""
    wanted: Dict[str, Any] = {}
    ids = set(map(queue.id_in, asked))
    needs_layout = any(package and "presentation" in package for package in asked.values())
    for job in website.publishing():
        if directory_jobs.is_design(job.request):
            raise CantPublish("Finish the current Articles release before requesting another one.")
        older = [name for name in job.about if queue.id_in(name) in ids]
        if queue.THERE_AGAIN in job.about:
            if older:
                let_go(job)
        elif any(map(website.is_live, older)):
            if job.problem:
                queue.stop(job)         # It is in. Whatever it waits for, the newer version waits for that as well.
        elif older or not job.step:
            # Don't make a separate, ordinary press depend on a pilot worker.
            # A founder can still explicitly publish both together.
            if not older and (needs_layout or presentation.enhanced(job.request)):
                continue
            queue.stop(job)
            packages = {queue.of_article(package["article_id"], package["version"]): package for package in job.request.get("articles") or ()}
            wanted.update({name: package for name, package in packages.items() if queue.id_in(name) not in ids and not website.is_live(name)})
    for job in website.jobs:
        if job.kind != WebsiteJob.CHECK:
            continue
        working, same_article = job.state == WebsiteJob.WORKING, not ids.isdisjoint(map(queue.id_in, job.about))
        if same_article and not (working and asked.keys() & set(job.about)):
            queue.stop(job)
        elif working and not same_article:
            queue.stop(job, for_now=True)
    return wanted


# --- what came back by itself ---------------------------------------------------------------------------------------

def wait_for_visitors(connection_id) -> None:
    """The founder brought something of ours back into their code themselves. It isn't on their website yet: their host has to build it
    first, and at Lovable they press Publish for it. So a worker waits until a visitor finds it, as after a press here, and only then
    do the screens call it live. Until then its ``seen_live_at`` is empty. Asking for it twice changes nothing, and this never fails:
    what nobody waits for is shown as in their code, and not as live."""
    try:
        with transaction.atomic():
            _wait_for_visitors(connection_id)
    except Exception:
        logger.exception("website_change_not_waited_for connection=%s", connection_id)


def _wait_for_visitors(connection_id) -> None:
    if not WebsiteChange.objects.filter(connection=connection_id, state=WebsiteChange.LIVE, landed__seen_live_at="").exists():
        return
    queue.lock(connection_id)
    connection = WebsiteConnection.objects.select_related("organization").get(pk=connection_id)
    website = Website(connection.organization)
    if website.connection != connection or website.standing["state"] in (NOT_CONNECTED, LEAVING):
        return
    if directory_jobs.protected(website.record):
        # Visitor-only work for a reviewed release is scheduled with its exact saved targets.
        return
    on_its_way = {queue.id_in(name) for job in website.jobs if job.kind != WebsiteJob.CHECK and not queue.is_ending(job) for name in job.about}
    newest = {row.article_id: row for row in website.on}            # Of each article, and of the articles page under no name.
    back = [row for row in newest.values() if row.landed.get("seen_live_at") == "" and (row.article_id or "setup") not in on_its_way]
    articles = list(website.packages_on(row.article_id for row in back if row.article_id).values())
    page = next((str(row.pk) for row in back if not row.article_id), "")
    while articles or page:
        some, articles = articles[:_MOST_AT_ONCE], articles[_MOST_AT_ONCE:]
        names = [queue.of_article(each["article_id"], each["version"]) for each in some] + [queue.of_setup(page)] * bool(page)
        queue.ask(connection, WebsiteJob.PUBLISH, about=[queue.THERE_AGAIN, *names], request={"articles": some, "setup": page, "there_again": True},
                  step="Going live")
        page = ""


def let_go(job: WebsiteJob) -> None:
    """Somebody pressed for something that ``job`` only waits for, and that is what counts. The rest is still waited for, by another one."""
    queue.stop(job)
    transaction.on_commit(partial(wait_for_visitors, job.connection_id))


# --- the articles -------------------------------------------------------------------------------------------------

def _written():
    """The app that keeps the articles. It knows nothing of publishing, and nothing here knows what is in an article."""
    if not apps.is_installed("founder_articles"):
        return None
    from founder_articles import publishing

    return publishing


def _articles(organization, only: Optional[Sequence[str]] = None) -> Iterable[Any]:
    written = _written()
    if written is None:
        return ()
    articles = written.of(organization)
    return articles if only is None else articles.filter(pk__in=only)


def _packages(organization, asked: Sequence[Mapping[str, str]], day: str, *, user, website: Optional["Website"] = None) -> Dict[str, Any]:
    """Each article as it goes to the website, when it still is what the founder saw. Never persist review tokens."""
    connection, setup = (website.connection, website.record) if website else (None, None)
    found, packages = {str(article.pk): article for article in _articles(organization, [each["id"] for each in asked])}, {}
    today = day_of(organization, day)
    for each in asked:
        article = found.get(each["id"])
        if article is None:
            raise CantPublish("We can't find this article any more.", 404)
        if why := _written().not_ready(article):
            raise CantPublish(why)
        package = _written().package_of(article)
        if package["version"] != each["version"]:
            raise CantPublish("This article changed since you looked. Read it once more, then publish.")
        if (not _written().reviewed(article, user, each.get("review"), connection, setup)
                or not presentation.matches(package, connection, setup)):
            raise CantPublish("Review the latest article layout before publishing.")
        packages[queue.of_article(each["id"], each["version"])] = {**package, "date": today}
    return packages


def day_of(organization, seen: str = "") -> str:
    """The day an article is published on, as the founder knows it: the one on their screen, when it is that day somewhere
    on earth now. Otherwise, as from an older app or before anybody pressed, the day where the startup is."""
    now = timezone.now()
    try:
        day = date.fromisoformat(seen)
    except ValueError:
        day = date.min
    if (now - timedelta(hours=12)).date() <= day <= (now + timedelta(hours=14)).date():
        return day.isoformat()
    zone = OrganizationContentConfig.objects.filter(organization=organization).values_list("default_timezone", flat=True).first()
    try:
        there = ZoneInfo(zone or _HOME)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        there = ZoneInfo(_HOME)
    return now.astimezone(there).date().isoformat()


# --- the website ---------------------------------------------------------------------------------------------------

def connection_of(organization):
    config = OrganizationContentConfig.objects.select_related("website_connection").filter(organization=organization).first()
    return config.website_connection if config else None


class Website:
    """A founder's website at this moment: what is on it, and what is on its way. With ``older`` also one that this app doesn't
    look after, and that its owner leaves through it (``older.py``). ``self.older`` says that it is such a one, or that nobody
    has looked yet what of ours was in its code before it came here."""

    def __init__(self, organization, *, locked: bool = False, older: bool = False) -> None:
        self.connection = connection_of(organization)
        self.standing, self.job = standing(self.connection)     # Where it stands, and the job that this is about.
        self.host, self.facts, self.site = "", {}, ""
        self.setup: Optional[WebsiteChange] = None      # The articles page, while it is not on their website.
        self.rows: List[WebsiteChange] = []             # Every change we made or began, and which of them are on it now.
        self.on: List[WebsiteChange] = []
        self.jobs: List[WebsiteJob] = []
        record = WebsiteSetup.objects.filter(connection=self.connection).only("facts").first() if self.connection else None
        self.record = record
        self.known = record is not None                 # Whether this app looks after it.
        self.older = older and self.connection is not None and not self.known
        if not self.known and not self.older:
            return
        self.facts, self.site = record.facts if record else {}, queue.address_of(self.connection, record)
        self.host = str(self.facts.get("host") or "")
        self.rows = list(WebsiteChange.objects.filter(connection=self.connection).defer("contents", "checked"))
        self.on = what_is_on(self.rows)
        self.setup = next((row for row in reversed(self.rows) if row.kind == WebsiteChange.SETUP and row.state in (
            WebsiteChange.WAITING, WebsiteChange.PUBLISHING)), None)
        self.jobs = queue.unfinished(self.connection, locked=locked)
        self.older = self.older or from_before.is_unseen(self.connection, self.facts, self.rows)

    @cached_property
    def begins_here(self) -> bool:
        """It is one from before this app, and its owner gets it ready with one press."""
        return from_before.begins_here(self.connection)

    @property
    def left(self) -> bool:
        """The founder disconnected it. What stayed there is in their own code, and nobody here can change it any more."""
        return self.connection is not None and self.connection.state == self.connection.State.DISCONNECTED

    @property
    def brings_page(self) -> bool:
        """A first article comes with an articles page that visitors will see. A website that had one gets none."""
        return self.setup is not None and bool(self.setup.made.get("files"))

    @cached_property
    def lists_its_own(self) -> bool:
        """They had articles before ours. So the page that lists them is theirs, and what we add to their code is no page of its own."""
        connects = WebsiteJob.objects.filter(connection=self.connection, kind=WebsiteJob.CONNECT, state=WebsiteJob.DONE, result__has_key="had_articles")
        said = connects.order_by("-created_at").values_list("result__had_articles", flat=True).first()
        if said is None:            # It is ready, and the first connect still tidies up what the older app had left open at GitHub.
            return bool(self.facts.get("newest_article"))
        return bool(said)

    @property
    def page_goes(self) -> Optional[WebsiteJob]:
        """What took the articles page out of their code, as long as nothing stops it and visitors may still find that page."""
        pages = {str(row.pk) for row in self.rows if row.kind == WebsiteChange.SETUP}
        removal = next((row for row in reversed(self.rows) if row.kind == WebsiteChange.REMOVAL), None)
        if removal is None or removal.state != WebsiteChange.LIVE or pages.isdisjoint(map(str, removal.takes_out)):
            return None
        return next((job for job in self.jobs if job.kind == WebsiteJob.REMOVE and not job.problem and not queue.is_ending(job)), None)

    def publishing(self) -> List[WebsiteJob]:
        """The newest first."""
        return [job for job in reversed(self.jobs) if job.kind == WebsiteJob.PUBLISH and not queue.is_ending(job)]

    def newest(self, article_id: str) -> Optional[WebsiteChange]:
        """How an article is on the website now."""
        return next((row for row in reversed(self.on) if row.article_id == article_id), None)

    def is_live(self, name: str) -> bool:
        """``name`` is what a job is about: an article in one version, or an articles page."""
        row = self.newest(queue.id_in(name))
        return bool(row and queue.of_article(row.article_id, row.article_version) == name) or any(
            row.kind == WebsiteChange.SETUP and queue.of_setup(row.pk) == name for row in self.on)

    @cached_property
    def not_there(self) -> Dict[str, Mapping[str, Any]]:
        """Why an article, or the articles page (``setup``), isn't there as it was published last: what that publish said when it ended
        without getting there, or that somebody took it out of their code since. What we took off for them is named by a removal."""
        ended = WebsiteJob.objects.filter(connection=self.connection, kind=WebsiteJob.PUBLISH, state__in=queue.ENDED).exclude(about__contains=[queue.THERE_AGAIN])
        last = {queue.id_in(name): job for job in ended.only("state", "about", "result").order_by("created_at") for name in job.about}
        went_in = {row.article_id or "setup": row.state for row in self.rows if row.kind != WebsiteChange.REMOVAL and row.state in (
            WebsiteChange.LIVE, WebsiteChange.TAKEN_BACK)}
        return {**{each: {"taken_out": True} for each, state in went_in.items() if state == WebsiteChange.TAKEN_BACK},
                **{each: job.result for each, job in last.items() if job.state == WebsiteJob.CANCELLED and job.result}}

    def packages_on(self, articles: Iterable[str]) -> Dict[str, Any]:
        """These articles as they went to the website the last time, for the ones that are on it. Who puts a newer version in
        their place has to know what the older one was."""
        live = {article: row for article in articles if (row := self.newest(article))}
        packages: Dict[str, Any] = {}
        for article, row in live.items():               # Before they disconnected and came back it was another connection.
            brought = WebsiteJob.objects.filter(connection__organization=self.connection.organization_id, kind=WebsiteJob.PUBLISH,
                                                about__contains=[queue.of_article(article, row.article_version)])
            asked = brought.order_by("-created_at").values_list("request", flat=True).first() or {}
            packages.update({article: package for package in asked.get("articles") or ()
                             if (str(package.get("article_id")), str(package.get("version"))) == (article, row.article_version)})
        return packages

    def address(self, row: WebsiteChange) -> str:
        """Where a visitor finds it."""
        page = next(iter(row.made.get("addresses") or ()), "") or row.kind == WebsiteChange.SETUP and str(self.facts.get("articles_at") or "")
        return str(row.landed.get("address") or "") or (f"{self.site.rstrip('/')}/{page.lstrip('/')}" if self.site and page else "")

    def to_open(self, row: WebsiteChange) -> str:
        """The same for a button, so that nobody gets an older copy."""
        return shown.to_open(self.address(row), row, self.rows)
