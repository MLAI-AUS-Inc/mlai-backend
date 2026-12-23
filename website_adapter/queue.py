"""The one queue for all work on founders' websites: who may work on what, and when.

Content Factory asks for work and nobody calls it back. A worker holds a job for three minutes and says every little
while that it is still there. When it goes quiet, the next one carries on from what the job saved. So a machine may die
at any moment and a founder's press is never lost, and never done twice.

Two rules are kept by the database itself: one job at a time is worked on for each website, and everything a worker hands
over is saved in one go or not at all. Whoever takes locks here takes the website first and its jobs after that.
"""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence

from django.db import IntegrityError, transaction
from django.db.models import Case, Exists, IntegerField, OuterRef, Q, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from content_factory.website_models import WebsiteConnection

from . import changes as list_of_changes, ending
from .changes import NotAllowed
from .models import WebsiteChange, WebsiteJob, WebsiteSetup
from .words import PROBLEMS

logger = logging.getLogger(__name__)

LEASE = timedelta(minutes=3)
PAUSES = tuple(timedelta(minutes=minutes) for minutes in (1, 5, 15, 60))        # After a turn that failed on our side.
MOST_FAILURES = 5
ENDED = (WebsiteJob.DONE, WebsiteJob.CANCELLED)
_WAITS_FOR_A_PERSON = (WebsiteJob.NEEDS_FOUNDER, WebsiteJob.NEEDS_US)
#: A founder is waiting for the first ones. A check goes last: a press on Publish checks for itself.
_ORDER = {WebsiteJob.DISCONNECT: 0, WebsiteJob.PUBLISH: 1, WebsiteJob.REMOVE: 1, WebsiteJob.CONNECT: 2, WebsiteJob.CHECK: 3}
_CANCEL, _MAKE_WAY, _ONCE_MORE = "cancel", "make_way", "once_more"
#: What a disconnect is about: whether our articles stay in their code.
KEEP, TAKE_OUT = "keep", "take_out"
_LARGE = ("saved", "request", "result")
_SETUP = ("facts", "method", "look", "notes", "prepared_commit", "prepared_at")
_MOST_LOOK = 8 * 1024 * 1024
#: Whether the founder did one of these is seen in seconds. The others need the whole website to be built again.
SEEN_AT_ONCE = frozenset({"reconnect_github", "needs_review_on_github", "press_publish_at_host", "host_refused", "site_does_not_build"})


class Lost(Exception):
    """The job is not this worker's, or not any more. It has to leave it alone."""


class Leaving(Exception):
    """The website is being disconnected. Nothing new starts there."""


# --- asking for work -----------------------------------------------------------------------------------------------

def of_article(article_id, version: str) -> str:
    """What a job is ``about`` when it checks or publishes an article in one version."""
    return f"{article_id}:{version}"


def of_setup(change_id) -> str:
    """The same for the articles page: the entry in the list of changes that adds it."""
    return f"setup:{change_id}"


def of_leaving(article_id) -> str:
    """What a job is ``about`` when it takes an article off, in whatever version it is there."""
    return f"article:{article_id}"


def id_in(name: str) -> str:
    """Which article a job is ``about``, in whatever version, or ``setup``."""
    kind, _, rest = name.partition(":")
    return rest if kind == "article" else kind


def is_ending(job: WebsiteJob) -> bool:
    return job.stop == _CANCEL


def unfinished(connection, *, locked: bool = False) -> List[WebsiteJob]:
    """Everything that is still to be done on a website, oldest first. ``locked`` keeps it as it is until the
    transaction ends: ``lock`` the website before."""
    jobs = WebsiteJob.objects.filter(connection=connection).exclude(state__in=ENDED).defer(*_LARGE).order_by("created_at", "pk")
    return list(jobs.select_for_update() if locked else jobs)


def lock(connection_id) -> None:
    """Nobody else changes what is to be done on this website until the transaction ends."""
    WebsiteConnection.objects.select_for_update(no_key=True).only("pk").get(pk=connection_id)


@transaction.atomic
def ask(connection, kind: str, *, request: Optional[Mapping[str, Any]] = None, about: Sequence[str] = (), user=None) -> WebsiteJob:
    """Put work in the queue. When all that it is ``about`` is on its way already, that job is the answer. A disconnect
    ends all other work first."""
    lock(connection.pk)
    others = unfinished(connection, locked=True)
    if kind != WebsiteJob.DISCONNECT and any(job.kind == WebsiteJob.DISCONNECT for job in others):
        raise Leaving
    for job in others:
        if job.kind == kind and not is_ending(job) and set(about) <= set(job.about):
            return job
    if kind == WebsiteJob.DISCONNECT:
        for job in others:
            stop(job)
    return WebsiteJob.objects.create(connection=connection, kind=kind, about=list(about), request=dict(request or {}), asked_by=user)


@transaction.atomic
def again(job: WebsiteJob, *, request: Optional[Mapping[str, Any]] = None, user=None, step: str = "") -> None:
    """Somebody asked for another go at a job that waits. ``request`` changes what it was asked, field by field. One that
    is only looking whether its problem is gone has another go right after that. ``step`` is what the founder reads until
    then."""
    job = _as_it_is(job)
    if job.state in ENDED or job.state == WebsiteJob.WORKING and not job.problem:
        return
    job.request = {**job.request, **(request or {})}
    if job.state == WebsiteJob.WORKING:
        job.stop = job.stop or _ONCE_MORE
    else:
        job.state, job.not_before, job.attempts = WebsiteJob.QUEUED, None, 0
    job.problem, job.problem_words, job.link, job.asked_by, job.step = "", "", "", user or job.asked_by, step or job.step
    job.save(update_fields=["request", "state", "stop", "not_before", "attempts", "problem", "problem_words", "link", "asked_by", "step", "updated_at"])


@transaction.atomic
def stop(job: WebsiteJob, *, for_now: bool = False) -> None:
    """End a job. One that is being worked on is asked to, and leaves at the next safe moment. ``for_now`` only makes way
    for something more urgent: it is done afterwards."""
    job = _as_it_is(job)
    if job.state == WebsiteJob.WORKING:
        job.stop = job.stop if for_now and job.stop else _MAKE_WAY if for_now else _CANCEL
        job.save(update_fields=["stop", "updated_at"])
    elif not for_now and job.state not in ENDED:
        _end(job, WebsiteJob.CANCELLED)
        job.save(update_fields=["state", "ended_at", "saved", "not_before", "updated_at"])


def _as_it_is(job: WebsiteJob) -> WebsiteJob:
    """The row as it is now, and nobody else changes it before we did."""
    return WebsiteJob.objects.select_for_update().defer(*_LARGE).get(pk=job.pk)


def look_now(jobs) -> int:
    """Something happened that these jobs may be waiting for."""
    now = timezone.now()
    waits = Q(not_before__gt=now, state__in=(WebsiteJob.QUEUED, *_WAITS_FOR_A_PERSON)) | Q(not_before=None, state=WebsiteJob.NEEDS_FOUNDER)
    return jobs.filter(waits).update(not_before=now)


def founder_is_back(connection) -> int:
    """A founder has the screen open, so what they had to do may be done. Looked at every little while, for as long as
    looking costs nothing."""
    return look_now(_seen_at_once(quiet=20).filter(connection=connection))


def heard_from_github(event: Any) -> int:
    """Something happened in a repository, or with our access to it. It may be what a founder had to do."""
    about = event if isinstance(event, dict) else {}
    repository, installation = (about[name].get("id") if isinstance(about.get(name), dict) else None for name in ("repository", "installation"))
    if not repository and not installation:
        return 0
    where = {"connection__repository_id": repository} if repository else {"connection__installation_id": str(installation)}
    return look_now(_seen_at_once(quiet=10).filter(**where))


def _seen_at_once(*, quiet: int):
    return WebsiteJob.objects.filter(state=WebsiteJob.NEEDS_FOUNDER, problem__in=SEEN_AT_ONCE, updated_at__lt=timezone.now() - timedelta(seconds=quiet))


# --- what the worker calls -----------------------------------------------------------------------------------------

def claim(worker: str, kinds: Sequence[str]) -> Optional[Dict[str, Any]]:
    """The next job, with everything the worker needs to know. None when there is nothing to do."""
    for _ in range(20):
        try:
            with transaction.atomic():
                job = _next(kinds)
                if job is None:
                    return None
                if job.state == WebsiteJob.WORKING and _is_over(job):
                    continue
                job.state, job.worker, job.stop = WebsiteJob.WORKING, worker, ""
                job.attempts, job.lease_until = job.attempts + 1, timezone.now() + LEASE
                job.save(update_fields=["state", "worker", "stop", "attempts", "lease_until", "updated_at"])
                return _with_its_website(job)
        except IntegrityError:
            logger.info("website_job_taken worker=%s", worker)      # Other work on the same website began in the same moment.
    return None


def _due(moment) -> Q:
    return (Q(state=WebsiteJob.QUEUED) & (Q(not_before=None) | Q(not_before__lte=moment)) | Q(state__in=_WAITS_FOR_A_PERSON, not_before__lte=moment)
            | Q(state=WebsiteJob.WORKING, lease_until__lt=moment))


def take(job_id, worker: str) -> bool:
    """Hold this one job, because nobody else comes for it. False while somebody is at work on its website."""
    try:
        with transaction.atomic():
            website = WebsiteJob.objects.values_list("connection_id", flat=True).get(pk=job_id)
            lock(website)
            jobs, now = unfinished(website, locked=True), timezone.now()
            for job in jobs:
                if job.state == WebsiteJob.WORKING and (job.lease_until > now or job.pk != job_id and not _is_over(job)):
                    return False
            job = next((job for job in jobs if job.pk == job_id), None)
            if job is None:
                return False
            job.state, job.worker, job.stop, job.lease_until = WebsiteJob.WORKING, worker, "", now + LEASE
            job.save(update_fields=["state", "worker", "stop", "lease_until", "updated_at"])
            return True
    except IntegrityError:
        return False


def nobody_came(minutes: int):
    """Work that could have been done for this long, on websites where nothing happened since. Our workers are down, or
    too few."""
    since = timezone.now() - timedelta(minutes=minutes)
    lately = WebsiteJob.objects.filter(connection=OuterRef("connection"), updated_at__gt=since)
    return WebsiteJob.objects.filter(_due(since), ~Exists(lately))


def _next(kinds: Sequence[str]) -> Optional[WebsiteJob]:
    there = WebsiteJob.objects.filter(connection=OuterRef("connection")).exclude(pk=OuterRef("pk"))
    busy = there.filter(state=WebsiteJob.WORKING)
    # Their host is at work on an older change of ours. A second one now would make it hard to say which of them it can't build.
    going_live = there.filter(state=WebsiteJob.QUEUED, not_before__isnull=False, attempts=0, problem="", created_at__lt=OuterRef("created_at"))
    first = Case(*(When(kind=kind, then=Value(place)) for kind, place in _ORDER.items()), output_field=IntegerField())
    return (WebsiteJob.objects.select_for_update(skip_locked=True).filter(_due(timezone.now()), ~Exists(busy), ~Exists(going_live), kind__in=list(kinds))
            .order_by(first, Coalesce("not_before", "created_at"), "created_at").first())


def _is_over(job: WebsiteJob) -> bool:
    """Its worker went quiet, and nobody has to carry on with it now."""
    if job.stop == _CANCEL:
        _end(job, WebsiteJob.CANCELLED)
    elif job.stop:
        job.state = WebsiteJob.QUEUED
    elif job.attempts >= MOST_FAILURES:
        _failed(job, "Its worker went quiet")
    else:
        return False
    _save(job)
    return True


def _held(job_id, worker: str) -> WebsiteJob:
    job = WebsiteJob.objects.select_for_update().defer(*_LARGE).filter(pk=job_id).first()
    if job is None or job.state != WebsiteJob.WORKING or job.worker != worker:
        raise Lost
    return job


def held(job_id, worker: str) -> WebsiteJob:
    """The job, when it is this worker's now. Nothing is locked."""
    job = WebsiteJob.objects.select_related("connection", "asked_by").defer(*_LARGE).filter(
        pk=job_id, state=WebsiteJob.WORKING, worker=worker).first()
    if job is None:
        raise Lost
    return job


@transaction.atomic
def beat(job_id, worker: str, *, step: str = "", saved: Optional[Mapping[str, Any]] = None, changes: Sequence[Mapping[str, Any]] = ()) -> bool:
    """The worker is still there. False when somebody asked it to stop."""
    job = _held(job_id, worker)
    job.lease_until, job.step = timezone.now() + LEASE, step[:200] or job.step
    fields = ["lease_until", "step", "updated_at"]
    if saved is not None:
        job.saved = dict(saved)
        fields.append("saved")
    job.save(update_fields=fields)
    list_of_changes.save(job.connection_id, changes)
    return not job.stop


@transaction.atomic
def finish(job_id, worker: str, answer: Mapping[str, Any]) -> None:
    """How a turn ended. All of it is saved, or none. An answer that came before is not taken twice."""
    found = WebsiteJob.objects.filter(pk=job_id).values_list("connection_id", "kind").first()
    if found is None:
        raise Lost
    website, kind = found
    if kind == WebsiteJob.DISCONNECT and answer.get("state") == WebsiteJob.DONE:
        ending.lock(website)
    lock(website)
    job = WebsiteJob.objects.select_for_update().defer("saved").filter(pk=job_id, worker=worker).first()
    if job is None:
        raise Lost
    if job.state != WebsiteJob.WORKING:
        return
    list_of_changes.save(job.connection_id, answer.get("changes") or ())
    _save_setup(job.connection_id, answer.get("setup"))
    job.saved, job.usd = dict(answer.get("saved") or {}), answer.get("usd") or 0
    state, words, again_in = answer.get("state"), str(answer.get("words") or ""), answer.get("again_in")
    if state == "again":
        _failed(job, words, again_in)
    elif state in ("later", *_WAITS_FOR_A_PERSON, *ENDED):
        job.attempts, job.problem, job.problem_words, job.link = 0, _known(answer.get("problem")), words[:4000], str(answer.get("link") or "")[:1000]
        job.result = dict(answer.get("result") or {})
        job.state = WebsiteJob.QUEUED if state == "later" else state
        job.not_before = None if again_in is None or state in ENDED else timezone.now() + _seconds(again_in)
    else:
        raise NotAllowed(f"A job can't end as {state!r}")
    if job.stop in (_MAKE_WAY, _ONCE_MORE) and job.state == WebsiteJob.CANCELLED or job.stop == _ONCE_MORE and job.state in _WAITS_FOR_A_PERSON:
        job.state, job.not_before, job.problem, job.problem_words, job.link = WebsiteJob.QUEUED, None, "", "", ""
    elif job.stop == _CANCEL and (job.state != WebsiteJob.DONE or KEEP in job.about):
        job.state = WebsiteJob.CANCELLED        # Whoever kept the articles, and then wanted them out after all, gets that.
    if job.state in ENDED:
        _end(job, job.state)
    _save(job)
    if job.state == WebsiteJob.DONE:
        _leave_to_us(job)
        if kind == WebsiteJob.DISCONNECT:
            ending.end(job)


def _leave_to_us(job: WebsiteJob) -> None:
    """Several articles were asked for and some could not go in with the others. Each of those stays asked for, as a job
    that waits for our staff."""
    why = {str(each.get("article_id")): str(each.get("why") or "") for each in job.result.get("left_out") or ()}
    for package in (job.request.get("articles") or ()) if why else ():
        if package["article_id"] in why:
            WebsiteJob.objects.create(connection_id=job.connection_id, kind=job.kind, state=WebsiteJob.NEEDS_US, problem="needs_a_person",
                                      problem_words=why[package["article_id"]][:4000], about=[of_article(package["article_id"], package["version"])],
                                      request={**job.request, "articles": [package]}, asked_by_id=job.asked_by_id)


def _known(problem: Any) -> str:
    if problem and problem not in PROBLEMS:
        raise NotAllowed(f"{problem!r} is not on the list of problems")
    return str(problem or "")


def _seconds(value: Any) -> timedelta:
    try:
        return timedelta(seconds=float(value))
    except (TypeError, ValueError, OverflowError):
        raise NotAllowed("Say in seconds when to look again") from None


def _failed(job: WebsiteJob, words: str, again_in: Optional[float] = None) -> None:
    """Our own side failed. It is tried again, with longer and longer pauses, and then a person looks at it."""
    job.problem_words = words[:4000]
    if job.attempts >= MOST_FAILURES:
        job.state, job.problem, job.link, job.not_before = WebsiteJob.NEEDS_US, "our_machine", "", None
    else:
        pause = PAUSES[min(max(job.attempts, 1), len(PAUSES)) - 1] if again_in is None else _seconds(again_in)
        job.state, job.not_before = WebsiteJob.QUEUED, timezone.now() + pause


def _end(job: WebsiteJob, state: str) -> None:
    job.state, job.ended_at, job.saved, job.not_before = state, timezone.now(), {}, None


def _save(job: WebsiteJob) -> None:
    job.lease_until, job.stop = None, ""
    job.save(update_fields=["state", "saved", "usd", "result", "problem", "problem_words", "link", "attempts", "not_before", "lease_until", "stop",
                            "ended_at", "updated_at"])


def _save_setup(connection_id, setup: Optional[Mapping[str, Any]]) -> None:
    """What a worker learnt about a website. Only what it sends is changed."""
    if not setup:
        return
    row = WebsiteSetup.objects.select_for_update().defer("look").filter(pk=connection_id).first()
    if row is None:
        raise NotAllowed("This website is not looked after here any more")
    fields = ["updated_at"]
    for name in _SETUP:
        if name not in setup:
            continue
        value = setup[name]
        if name == "facts":
            value = {**row.facts, **(value or {})}
        elif name == "method":
            row.method_version += 1
            fields.append("method_version")
        elif name == "look":
            value = list_of_changes.read_bytes(value, most=_MOST_LOOK) if value else None
        elif name == "prepared_at":
            value = parse_datetime(str(value)) if value else None
        elif name == "prepared_commit":
            value = str(value or "")
        setattr(row, name, value)
        fields.append(name)
    row.save(update_fields=fields)


# --- what the worker gets -----------------------------------------------------------------------------------------

def _with_its_website(job: WebsiteJob) -> Dict[str, Any]:
    connection = WebsiteConnection.objects.select_related("organization").get(pk=job.connection_id)
    setup = WebsiteSetup.objects.filter(pk=connection.pk).defer("look").first()
    rows = WebsiteChange.objects.filter(connection=connection).order_by("number")
    return {"id": str(job.pk), "kind": job.kind, "request": job.request, "saved": job.saved, "attempts": job.attempts,
            "website": about(connection, setup), "setup": _setup(setup), "author": author(job, connection),
            "changes": [list_of_changes.sent(row, contents=row.state in (WebsiteChange.WAITING, WebsiteChange.PUBLISHING)) for row in rows],
            "others": [{"id": str(other.pk), "kind": other.kind, "state": other.state} for other in unfinished(connection) if other.pk != job.pk]}


def about(connection, setup: Optional[WebsiteSetup]) -> Dict[str, str]:
    """Which website it is: its repository, its branch, the folder of its app, and the address visitors know."""
    return {"id": str(connection.pk), "repository": connection.github_repo, "branch": connection.branch, "app_folder": connection.app_root,
            "address": address_of(connection, setup)}


def address_of(connection, setup: Optional[WebsiteSetup]) -> str:
    address = connection.site_url or (setup.facts.get("address") if setup else "") or connection.organization.domain or ""
    return address if not address or "://" in address else f"https://{address}"


def _setup(setup: Optional[WebsiteSetup]) -> Optional[Dict[str, Any]]:
    if setup is None:
        return None
    return {"facts": setup.facts, "method": setup.method, "method_version": setup.method_version, "notes": setup.notes,
            "prepared_commit": setup.prepared_commit, "prepared_at": setup.prepared_at.isoformat() if setup.prepared_at else None}


def author(job: WebsiteJob, connection) -> Dict[str, Any]:
    """Whose GitHub name our commits carry: whoever pressed, or else whoever connected the website. A host like Vercel
    only builds a private repository's commit when its author may open the project there."""
    from integrations.models import GitHubInstallation

    names = dict(GitHubInstallation.objects.filter(installation_id=connection.installation_id).exclude(github_user_name="")
                 .values_list("user_id", "github_user_name"))
    return {"login": names.get(job.asked_by_id) or names.get(connection.authorized_by_id) or "", "id": None}
