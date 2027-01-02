"""The one queue for all work on founders' websites: who may work on what, and when.

Content Factory asks for work and nobody calls it back. A worker holds a job for three minutes and says every little
while that it is still there. When it goes quiet, the next one carries on from what the job saved. So a machine may die
at any moment and a founder's press is never lost, and never done twice.

Two rules are kept by the database itself: one job at a time is worked on for each website, and everything a worker hands
over is saved in one go or not at all. Whoever takes locks here takes the website first and its jobs after that.
"""
from __future__ import annotations

from datetime import timedelta
from functools import partial, reduce
import logging
from math import ceil
from operator import or_
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Case, Exists, IntegerField, OuterRef, Q, Sum, Value, When
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from content_factory.website_models import WebsiteConnection

from . import authority, changes as list_of_changes, destination, directory_jobs, ending, legacy_host, older, presentation, registry, withdrawal
from .changes import NotAllowed
from .directory_contract import CAPABILITY, PRIVATE
from .models import WebsiteChange, WebsiteJob, WebsiteSetup
from .words import PROBLEMS

logger = logging.getLogger(__name__)

LEASE = timedelta(minutes=3)
PAUSES = tuple(timedelta(minutes=minutes) for minutes in (1, 5, 15, 60))        # After a turn that failed on our side.
MOST_FAILURES = 5
#: Minutes for one website, for who waits behind it. Most connects take 3 to 14, and most checks of an article 2 to 8.
_EACH = {WebsiteJob.CONNECT: 10, WebsiteJob.CHECK: 5}
ENDED = (WebsiteJob.DONE, WebsiteJob.CANCELLED)
_WAITS_FOR_A_PERSON = (WebsiteJob.NEEDS_FOUNDER, WebsiteJob.NEEDS_US)
#: A founder presses a button for these, and the same workers do them that look and check.
_PRESSED = Q(kind__in=(WebsiteJob.DISCONNECT, WebsiteJob.PUBLISH, WebsiteJob.REMOVE))
#: A founder is waiting for the first ones. A check goes last: a press on Publish checks for itself.
_ORDER = {WebsiteJob.DISCONNECT: 0, WebsiteJob.PUBLISH: 1, WebsiteJob.REMOVE: 1, WebsiteJob.CONNECT: 2, WebsiteJob.CHECK: 3}
#: What begins again tomorrow when today's money is spent.
WAITS_FOR_MONEY = frozenset({WebsiteJob.CONNECT, WebsiteJob.CHECK})
_CANCEL, _MAKE_WAY, _ONCE_MORE = "cancel", "make_way", "once_more"
#: On a job that ended, instead of what a next attempt would start from: nothing is kept beside it any more.
_EMPTIED = {"emptied": True}
#: What a disconnect is about: whether our articles stay in their code.
KEEP, TAKE_OUT = "keep", "take_out"
#: What a check is about that only finds out what of ours is in the code of an older website (``older.py``).
LOOK_BACK = "look_back"
#: And one that only looks whether the list of changes is still true, after somebody touched a file of ours (``put_back.py``).
LOOK = "look"
#: And one that sees whether their website has another design now, because somebody is about to read an article (``trying.py``).
PREVIEW = "preview"
#: What a publish is about that nobody pressed for, because they brought something of ours back into their code themselves. It puts
#: nothing in, and ends when a visitor finds that. Whatever somebody pressed for doesn't wait for it (``publishing.wait_for_visitors``).
THERE_AGAIN = "there_again"
#: Nobody pressed anything for these, and looking costs nothing.
BY_ITSELF = (LOOK_BACK, LOOK, PREVIEW, THERE_AGAIN)
#: And a check that only sees what the pictures on their website have in common (``own_pictures.py``). It costs about 10 cents. Nothing
#: waits for it, so everything else goes first, and nobody has to hear when it comes to nothing.
PICTURES = "pictures"
#: What a worker has to be able to do for it.
CAN_SEE_PICTURES = "pictures_v1"
#: No founder and nobody of our staff waits for these.
UNASKED = (*BY_ITSELF, PICTURES)
_LARGE = ("saved", "request", "result")
_SETUP = ("facts", "method", "look", "notes", "prepared_commit", "prepared_at")
_MOST_LOOK = 8 * 1024 * 1024
#: These are about the website as a whole, whatever the job was that ran into them.
WHOLE_WEBSITE = frozenset({"reconnect_github", "choose_website"})
#: Whether the founder did one of these is seen in seconds. The others need the whole website to be built again.
SEEN_AT_ONCE = frozenset({"reconnect_github", "needs_review_on_github", "press_publish_at_host", "publish_it_yourself", "host_refused",
                          "host_is_full", "site_does_not_build"})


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
def ask(connection, kind: str, *, request: Optional[Mapping[str, Any]] = None, about: Sequence[str] = (), user=None, step: str = "") -> WebsiteJob:
    """Put work in the queue. When all that it is ``about`` is on its way already, that job is the answer. A disconnect
    ends all other work first. ``step`` is what the founder reads until a worker says more."""
    lock(connection.pk)
    others = unfinished(connection, locked=True)
    if kind != WebsiteJob.DISCONNECT and any(job.kind == WebsiteJob.DISCONNECT for job in others):
        raise Leaving
    request = dict(request or {})
    if kind == WebsiteJob.CHECK and CAPABILITY not in request:
        record = WebsiteSetup.objects.filter(pk=connection.pk).only("facts").first()
        if directory_jobs.protected(record):
            data = directory_jobs.state(record)
            request[CAPABILITY] = directory_jobs.envelope(connection, data.get("revision", directory_jobs.target(connection)), "inspect")
    for job in others:
        if job.kind != kind or is_ending(job):
            continue
        if directory_jobs.is_design(request) or directory_jobs.is_design(job.request):
            if kind == WebsiteJob.PUBLISH:
                if (request.get(PRIVATE) and request[PRIVATE] == job.request.get(PRIVATE)
                        and job.asked_by_id == getattr(user, "pk", None) and sorted(about) == sorted(job.about)):
                    return job
                raise NotAllowed("An exact website release is already pending")
            if kind == WebsiteJob.CONNECT:
                return job
            if set(about) == set(job.about):
                if request.get(CAPABILITY) == job.request.get(CAPABILITY) and request.get("articles") == job.request.get("articles"):
                    return job
                stop(job)
        elif set(about) <= set(job.about):
            return job
    if kind == WebsiteJob.DISCONNECT:
        for job in others:
            stop(job)
    request = destination.scoped_request(connection, kind, dict(request or {}))
    return WebsiteJob.objects.create(connection=connection, kind=kind, about=list(about), request=request, asked_by=user, step=step)


@transaction.atomic
def again(job: WebsiteJob, *, request: Optional[Mapping[str, Any]] = None, user=None, step: str = "") -> None:
    """Somebody asked for another go at a job that waits. ``request`` changes what it was asked, field by field. One that
    is only looking whether its problem is gone has another go right after that. ``step`` is what the founder reads until
    then."""
    job = _as_it_is(job)
    if job.state in ENDED or job.state == WebsiteJob.WORKING and not job.problem:
        return
    if legacy_host.MARK in job.request:
        look_now(WebsiteJob.objects.filter(pk=job.pk))
        return
    if job.kind == WebsiteJob.PUBLISH and directory_jobs.is_design(job.request):
        if request or user and user.pk != job.asked_by_id:
            return
        setup = WebsiteSetup.objects.filter(pk=job.connection_id).defer("look").first()
        rows = WebsiteChange.objects.filter(connection_id=job.connection_id).defer("contents", "checked")
        if not directory_jobs.allowed(job, job.connection, setup, list(rows)):
            return
    job.request = {**job.request, **(request or {})}
    if job.kind in (WebsiteJob.CONNECT, WebsiteJob.CHECK) and not job.saved:
        job.request = destination.scoped_request(job.connection, job.kind, job.request)
    if job.state == WebsiteJob.WORKING:
        job.stop = job.stop or _ONCE_MORE
    else:
        job.state, job.not_before, job.attempts = WebsiteJob.QUEUED, None, 0
    job.problem, job.problem_words, job.link, job.asked_by, job.step = "", "", "", user or job.asked_by, step or job.step
    job.save(update_fields=["request", "state", "stop", "not_before", "attempts", "problem", "problem_words", "link", "asked_by", "step", "updated_at"])


@transaction.atomic
def stop(job: WebsiteJob, *, for_now: bool = False, result: Optional[Mapping[str, Any]] = None) -> None:
    """End a job. One that is being worked on is asked to, and leaves at the next safe moment. ``for_now`` only makes way
    for something more urgent: it is done afterwards. ``result`` says why it ended, when nobody is working on it."""
    job = _as_it_is(job)
    if job.state == WebsiteJob.WORKING:
        job.stop = job.stop if for_now and job.stop else _MAKE_WAY if for_now else _CANCEL
        job.save(update_fields=["stop", "updated_at"])
    elif not for_now and job.state not in ENDED:
        _end(job, WebsiteJob.CANCELLED)
        job.result = dict(job.result if result is None else result)
        job.save(update_fields=["state", "ended_at", "saved", "not_before", "result", "updated_at"])


def _as_it_is(job: WebsiteJob) -> WebsiteJob:
    """The row as it is now, and nobody else changes it before we did."""
    return WebsiteJob.objects.select_for_update().defer(*_LARGE).get(pk=job.pk)


def left_behind():
    """Work on websites that nobody is connected to any more, while its pictures are still there. ``ending.let_go`` forgot
    what we knew about those websites. Where we only lost our access, nothing is forgotten."""
    gone = (WebsiteConnection.State.DISCONNECTED, WebsiteConnection.State.REVOKED)
    ended = WebsiteJob.objects.filter(state__in=ENDED, connection__state__in=gone, connection__website_setup__facts={}).exclude(saved=_EMPTIED)
    return ended.select_related("connection").defer("saved", "request").order_by("created_at", "pk")


def emptied(job: WebsiteJob, result: Mapping[str, Any]) -> None:
    """They are gone. ``result`` is what it found out, without them."""
    WebsiteJob.objects.filter(pk=job.pk, state__in=ENDED).update(saved=_EMPTIED, result=dict(result))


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

def claim(worker: str, kinds: Sequence[str], *, capabilities: Sequence[str] = ()) -> Optional[Dict[str, Any]]:
    """The next job, with everything the worker needs to know. None when there is nothing to do."""
    may = Q(kind__in=list(kinds))
    if CAPABILITY not in capabilities:
        may &= ~Q(request__has_key=CAPABILITY)
    if CAN_SEE_PICTURES not in capabilities:
        may &= ~Q(about__contains=[PICTURES])
    if money_is_spent():
        may &= ~Q(kind__in=WAITS_FOR_MONEY) | reduce(or_, (Q(about__contains=[name]) for name in BY_ITSELF))
    # A worker that can't carry an article leaves its lease, attempts and queue
    # position alone. Skipping such a job doesn't use up a retry or block older workers.
    skipped, retries = [], 0
    while retries < 20:
        try:
            with transaction.atomic():
                job = _next(may & ~Q(pk__in=skipped) if skipped else may)
                if job is None:
                    return None
                if job.state == WebsiteJob.WORKING and _is_over(job):
                    retries += 1
                    continue
                if not set(presentation.required(job.request, ())).issubset(capabilities):
                    skipped.append(job.pk)
                    continue
                connection = WebsiteConnection.objects.select_related("organization").get(pk=job.connection_id)
                setup = WebsiteSetup.objects.filter(pk=connection.pk).defer("look").first()
                protected = (job.kind in (WebsiteJob.CONNECT, WebsiteJob.CHECK, WebsiteJob.PUBLISH)
                             and THERE_AGAIN not in job.about and authority.protected(connection))
                if protected and (not authority.enabled() or not {destination.CAPABILITY, "github_v1"}.issubset(capabilities)):
                    skipped.append(job.pk)
                    continue
                rows = list(WebsiteChange.objects.filter(connection=connection).order_by("number"))
                observer = (legacy_host.MARK in job.request or
                            (protected or directory_jobs.protected(setup)) and legacy_host.waiting(job))
                if observer or directory_jobs.blocked(setup, job.kind) or directory_jobs.is_design(job.request):
                    # A concurrent founder holds the website before its jobs.
                    # Never wait for that parent lock while holding a job.
                    connection = WebsiteConnection.objects.select_related("organization").select_for_update(
                        skip_locked=True, of=("self",), no_key=True).filter(pk=job.connection_id).first()
                    if not connection:
                        skipped.append(job.pk)
                        continue
                    if CAPABILITY not in capabilities:
                        skipped.append(job.pk)
                        continue
                    if observer:
                        # Re-read the setup and ledger after acquiring the website lock.
                        setup = WebsiteSetup.objects.filter(pk=connection.pk).defer("look").first()
                        if claim := legacy_host.claim(job, worker, connection, setup, list(
                                WebsiteChange.objects.filter(connection=connection).defer("contents"))):
                            return claim
                        skipped.append(job.pk)
                        continue
                    # A publisher may be paused just after sending the request. A
                    # worker can still reconcile that exact PR with read access.
                    permitted = directory_jobs.allowed(job, connection, setup, rows)
                    reconcile = not permitted and directory_jobs.can_reconcile(job, connection, setup)
                    if reconcile != bool(job.request.get("reconcileOnly")):
                        if reconcile:
                            job.request["reconcileOnly"] = True
                        else:
                            job.request.pop("reconcileOnly", None)
                        job.save(update_fields=["request"])
                    if not permitted and not reconcile:
                        if settings.ARTICLES_DIRECTORY_WRITES_PAUSED and job.kind == WebsiteJob.PUBLISH and THERE_AGAIN not in job.about:
                            skipped.append(job.pk)
                            continue
                        _hold_directory(job, rows)
                        retries += 1
                        continue
                if job.kind in (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT):
                    if withdrawal.CAPABILITY in job.request and withdrawal.CAPABILITY not in capabilities:
                        skipped.append(job.pk)
                        continue
                    if not withdrawal.checked(job, connection, rows=rows, setup=setup):
                        _end(job, WebsiteJob.CANCELLED)
                        job.result = {"scope_changed": True}
                        _save(job)
                        retries += 1
                        continue
                if protected and not destination.eligible(job, connection, setup):
                    _layout_changed(job, rows)
                    retries += 1
                    continue
                live = list_of_changes.what_is_on(rows)
                if job.kind == WebsiteJob.PUBLISH and directory_jobs.is_design(job.request):
                    request = dict(job.request)  # Resume the previous live package exactly, even after a merge.
                else:
                    request = {**job.request, **_as_live(job, live)}
                taking_out = (job.kind == WebsiteJob.REMOVE and job.request.get("all")) or (job.kind == WebsiteJob.DISCONNECT and KEEP not in job.about)
                pending = [row for row in rows if row.state in (WebsiteChange.WAITING, WebsiteChange.PUBLISHING)]
                uses_method = job.kind in (WebsiteJob.CONNECT, WebsiteJob.CHECK, WebsiteJob.PUBLISH)
                if job.kind == WebsiteJob.CONNECT and job.saved and job.request.get("offered_article_native"):
                    # A paused agent can already have written a program using the new reader.
                    request["requires_article_native"] = True
                required = presentation.required(request, live + pending, taking_out=taking_out, setup=setup, uses_method=uses_method)
                if required:
                    if not set(required).issubset(capabilities):
                        skipped.append(job.pk)
                        continue
                    if (job.kind in (WebsiteJob.CHECK, WebsiteJob.PUBLISH) and THERE_AGAIN not in job.about and not request.get("reconcileOnly")
                            and not presentation.current(request, connection, setup, live)):
                        _layout_changed(job, rows)
                        retries += 1
                        continue
                job.state, job.worker, job.stop = WebsiteJob.WORKING, worker, ""
                job.attempts, job.lease_until = job.attempts + 1, timezone.now() + LEASE
                fields = ["state", "worker", "stop", "attempts", "lease_until", "updated_at"]
                # Resumed work may already see a new method or a landed removal with no remaining live proof.
                if presentation.ARTICLE_NATIVE in required:
                    if not job.request.get("requires_article_native"):
                        job.request["requires_article_native"] = True
                        fields.append("request")
                elif (job.kind in (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT) and presentation.ARTICLE_COMPONENTS in required
                      and not job.request.get("requires_article_components")):
                    job.request["requires_article_components"] = True
                    fields.append("request")
                if job.kind == WebsiteJob.PUBLISH:
                    stamp = presentation.stamp(connection, setup) if presentation.enhanced(request) and THERE_AGAIN not in job.about else ""
                    if stamp != job.request.get("approved_layout", ""):
                        job.request.pop("approved_layout", None)
                        if stamp:
                            job.request["approved_layout"] = stamp
                        fields.append("request")
                if job.kind == WebsiteJob.CONNECT and _offer_binding(job, connection, capabilities):
                    request = dict(job.request)
                    fields.append("request")
                # The lease and replay evidence belongs only to this backend.
                for field in (PRIVATE, "approved_layout", "requires_article_components", "requires_article_native", "offered_article_native", withdrawal.RECEIPT):
                    request.pop(field, None)
                job.save(update_fields=fields)
                return _with_its_website(job, connection, setup, rows, request)
        except IntegrityError:
            retries += 1
            logger.info("website_job_taken worker=%s", worker)      # Other work on the same website began in the same moment.
    return None


def _offer_binding(job: WebsiteJob, connection, capabilities: Sequence[str]) -> bool:
    """Only a negotiated connect can enrol. A legacy worker still connects the website as usual."""
    request = dict(job.request)
    request.pop("quick_answers", None)
    request.pop("article_components", None)
    request.pop("offered_article_native", None)
    if presentation.QUICK_ANSWERS in capabilities and not request.get("only"):
        from founder_articles import quick_answers

        if (presentation.ARTICLE_COMPONENTS in capabilities and presentation.ARTICLE_NATIVE in capabilities
                and quick_answers.components_eligible(connection.organization_id)):
            request.update(quick_answers=True, article_components=True, offered_article_native=True)
        elif quick_answers.eligible(connection.organization_id):
            request["quick_answers"] = True
    if request == job.request:
        return False
    job.request = request
    return True


def _hold_directory(job, rows):
    """Keep a possibly opened PR for manual resolution instead of broadening or replaying it."""
    if job.kind == WebsiteJob.PUBLISH and (job.saved or job.step or any(row.state == WebsiteChange.PUBLISHING for row in rows)):
        job.state, job.problem, job.not_before = WebsiteJob.NEEDS_US, "needs_a_person", None
        job.problem_words = "The directory approval or publisher changed. Check the existing release before resuming."
    else:
        _end(job, WebsiteJob.CANCELLED)
        job.result = {"look_again": True}
    _save(job)
    if job.kind == WebsiteJob.PUBLISH and directory_jobs.is_design(job.request):
        directory_jobs.observed(job)


def _layout_changed(job: WebsiteJob, rows: Sequence[WebsiteChange]) -> None:
    """Never replay a different method. If GitHub might already have work, preserve it for inspection."""
    if job.kind == WebsiteJob.PUBLISH and any(row.state in (WebsiteChange.PUBLISHING, WebsiteChange.LIVE)
                                               and (of_setup(row.pk) if row.kind == WebsiteChange.SETUP else of_article(row.article_id, row.article_version))
                                               in job.about for row in rows):
        job.state, job.problem, job.not_before = WebsiteJob.NEEDS_US, "needs_a_person", None
        job.problem_words = "The approved article layout cannot be replayed. Check the existing change before continuing."
    else:
        _end(job, WebsiteJob.CANCELLED)
        job.result = {"layout_changed": True}
    _save(job)


def money_is_spent() -> bool:
    """Whether today's work on all websites has cost as much as it may in one day. What a founder pressed Publish for, or
    wants taken out, goes on."""
    today = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    spent = WebsiteJob.objects.filter(updated_at__gte=today).aggregate(usd=Sum("usd"))["usd"] or 0
    return spent >= settings.WEBSITE_ADAPTER_DAILY_USD


def begins_tomorrow(job: WebsiteJob) -> str:
    """In about how much time somebody begins with a job that waits because today's money is spent, in words. Empty when it
    doesn't wait for that."""
    waits = job.state == WebsiteJob.QUEUED and job.kind in WAITS_FOR_MONEY and set(UNASKED).isdisjoint(job.about)
    if not waits or not settings.WEBSITE_ADAPTER_DAILY_USD or not money_is_spent():     # With nothing to spend, tomorrow is no better.
        return ""
    now = timezone.now()
    hours = ceil((now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1) - now) / timedelta(hours=1))
    return "an hour" if hours == 1 else f"{hours} hours"


def minutes_in_line(job: WebsiteJob) -> int:
    """In about how many minutes somebody begins with a job, while all workers do the same for others. 0 when it may be any moment."""
    now, each = timezone.now(), _EACH.get(job.kind)
    if not each or job.state != WebsiteJob.QUEUED or job.step or job.updated_at > now - timedelta(seconds=30):
        return 0
    same = WebsiteJob.objects.filter(kind=job.kind)
    # Whoever ended a turn a moment ago is about to take the next one, so they count as well.
    just_ended = ~Q(state__in=(WebsiteJob.QUEUED, WebsiteJob.WORKING)) & Q(updated_at__gte=now - timedelta(minutes=1))
    at_work = same.filter(Q(state=WebsiteJob.WORKING, lease_until__gte=now) | just_ended).exclude(worker="")
    workers = at_work.values("worker").distinct().count()
    first = same.filter(_due(now)).annotate(since=Coalesce("not_before", "created_at")).filter(since__lt=job.created_at)
    for name in UNASKED:
        first = first.exclude(about__contains=[name])           # Looking takes seconds, or goes last.
    return 5 * ceil((first.count() + 1) * each / workers / 5) if workers else 0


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
            if job is None or directory_jobs.is_design(job.request):
                return False
            if directory_jobs.blocked(WebsiteSetup.objects.filter(pk=website).only("facts").first(), job.kind):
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
    return WebsiteJob.objects.filter(_due(since), ~Exists(lately)).exclude(about__contains=[PICTURES])


def _next(may: Q) -> Optional[WebsiteJob]:
    first = Case(When(about__contains=[PICTURES], then=Value(len(_ORDER))), *(When(kind=kind, then=Value(place)) for kind, place in _ORDER.items()), output_field=IntegerField())
    return _to_be_done(may).select_for_update(skip_locked=True).order_by(first, Coalesce("not_before", "created_at"), "created_at").first()


def _to_be_done(may: Q):
    """What a worker can begin with now."""
    there = WebsiteJob.objects.filter(connection=OuterRef("connection")).exclude(pk=OuterRef("pk"))
    busy = there.filter(state=WebsiteJob.WORKING)
    # Their host is at work on an older change of ours. A second one now would make it hard to say which of them it can't build.
    going_live = there.filter(state=WebsiteJob.QUEUED, not_before__isnull=False, attempts=0, problem="", created_at__lt=OuterRef("created_at"))
    only_looks = Q(about__contains=[THERE_AGAIN])
    return WebsiteJob.objects.filter(_due(timezone.now()), may, ~Exists(busy), only_looks | ~Exists(going_live.exclude(only_looks)))


def _is_over(job: WebsiteJob) -> bool:
    """Its worker went quiet, and nobody has to carry on with it now."""
    if legacy_host.MARK in job.request:
        legacy_host.finish(job, {})
        return True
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
    if (website := WebsiteJob.objects.filter(pk=job_id).values_list("connection_id", flat=True).first()):
        lock(website)               # The founder may be changing the same at this moment.
    job = WebsiteJob.objects.select_for_update().defer(*_LARGE).filter(pk=job_id).first()
    if job is None or job.state != WebsiteJob.WORKING or job.worker != worker:
        raise Lost
    return job


def held(job_id, worker: str, *, write: bool = False) -> WebsiteJob:
    """The job, when it is this worker's now. Nothing is locked."""
    jobs = WebsiteJob.objects.select_related("connection", "asked_by").defer(*_LARGE)
    if write:
        jobs = jobs.annotate(approved_layout=KT("request__approved_layout"))
    job = jobs.filter(pk=job_id, state=WebsiteJob.WORKING, worker=worker).first()
    if job is None or not job.lease_until or job.lease_until <= timezone.now():
        raise Lost
    return job


def may_write(job: WebsiteJob, *, target_revision="", directory_revision="", withdrawal_revision="") -> bool:
    """A private job never gets a write key. Withdrawal is independent of forward publication."""
    if (job.stop or not job.lease_until or job.lease_until <= timezone.now()
            or job.kind in (WebsiteJob.CONNECT, WebsiteJob.CHECK) or THERE_AGAIN in job.about
            or legacy_host.MARK in job.request):
        return False
    if job.kind in (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT):
        if withdrawal.CAPABILITY in job.request:
            plan = job.request[withdrawal.CAPABILITY]
            if not isinstance(plan, dict) or not withdrawal_revision or plan.get("scope") != withdrawal_revision:
                return False
        return (job.connection.state not in (WebsiteConnection.State.DISCONNECTED, WebsiteConnection.State.REVOKED)
                and withdrawal.checked(job, job.connection))
    from .publishing import connection_of, may_publish

    connection = job.connection
    if (connection.state != WebsiteConnection.State.CONNECTED
            or connection_of(connection.organization) != connection or not may_publish(job.asked_by, connection.organization)):
        return False
    setup = WebsiteSetup.objects.filter(pk=connection.pk).defer("look").first()
    if directory_jobs.is_design(job.request) or directory_jobs.blocked(setup, job.kind):
        if (job.kind != WebsiteJob.PUBLISH or job.state != WebsiteJob.WORKING or job.request.get("reconcileOnly")
                or job.request.get(CAPABILITY, {}).get("verifyOnly") or directory_jobs.state(setup).get("release", {}).get("landed")):
            return False
        rows = list(WebsiteChange.objects.filter(connection_id=job.connection_id).defer("contents", "checked"))
        if not directory_jobs.allowed(job, connection, setup, rows):
            return False
    if setup and destination.blocker(connection, setup):
        return False
    if authority.protected(connection):
        binding = job.request.get(destination.CAPABILITY) or {}
        if (not directory_revision or not target_revision or binding.get("targetRevision") != target_revision
                or binding.get("revision") != directory_revision or not destination.eligible(job, connection, setup, writing=True)):
            return False
    return not job.approved_layout or presentation.stamp(connection, setup) == job.approved_layout


@transaction.atomic
def beat(job_id, worker: str, *, step: str = "", saved: Optional[Mapping[str, Any]] = None, changes: Sequence[Mapping[str, Any]] = (),
         setup: Optional[Mapping[str, Any]] = None) -> bool:
    """The worker is still there. False when somebody asked it to stop."""
    job = _held(job_id, worker)
    if not job.lease_until or job.lease_until <= timezone.now():
        raise Lost
    if legacy_host.MARK in job.request:
        # A visit cannot update setup, replace the sender checkpoint or
        # record changes. Only the terminal observation may add a timestamp.
        if not legacy_host.heartbeat(job, setup, changes):
            legacy_host.finish(job, {})
            return False
        job.lease_until = timezone.now() + LEASE
        job.save(update_fields=["lease_until", "updated_at"])
        return True
    if changes and job.request.get(CAPABILITY, {}).get("verifyOnly"):
        raise NotAllowed("Visitor checks cannot change the branch ledger.")
    if not _valid_callback(job, setup):
        if job.kind == WebsiteJob.PUBLISH:
            _save_landed(job, changes)
        return False
    job.lease_until, job.step = timezone.now() + LEASE, step[:200] or job.step
    fields = ["lease_until", "step", "updated_at"]
    if saved is not None:
        job.saved = dict(saved)
        fields.append("saved")
    if not job.stop and _gives_way(job):
        job.stop = _MAKE_WAY                # Somebody pressed a button on another website, and may wait for this very worker.
        fields.append("stop")
    job.save(update_fields=fields)
    if _is_unwanted(job):
        return False
    if changes or setup:
        if changes and job.request.get("reconcileOnly"):
            _save_landed(job, changes)
        elif changes:
            list_of_changes.save(job.connection_id, changes, directory=directory_jobs.is_design(job.request), packages=job.request.get("articles") or (),
                                 native=job.request.get("requires_article_native") is True)
            if job.kind == WebsiteJob.REMOVE or any(change.get("state") == WebsiteChange.TAKEN_BACK for change in changes):
                directory_jobs.withdrawn(job.connection_id)
        if setup:
            _save_setup(job.connection_id, _observations(job, setup), native=_native_reader(job))
        if any((change.get("landed") or {}).get("seen_live_at") == "" for change in changes):
            _what_came_back(job.connection_id)
    return not job.stop


def _gives_way(job: WebsiteJob) -> bool:
    if PREVIEW not in job.about and PICTURES not in job.about:
        return False
    behind = WebsiteJob.objects.filter(_due(timezone.now()), connection=job.connection_id).exclude(pk=job.pk)
    return _to_be_done(_PRESSED).exists() or PICTURES in job.about and behind.exists()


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
    if legacy_host.MARK in job.request:
        if not job.lease_until or job.lease_until <= timezone.now():
            raise Lost
        legacy_host.finish(job, answer)
        return
    if kind in (WebsiteJob.CONNECT, WebsiteJob.CHECK) and (not job.lease_until or job.lease_until <= timezone.now()):
        raise Lost
    if kind == WebsiteJob.DISCONNECT and answer.get("state") == WebsiteJob.DONE:
        if not withdrawal.checked(job, job.connection):
            answer = {"state": WebsiteJob.CANCELLED, "result": {"scope_changed": True}}
    if answer.get("changes") and job.request.get(CAPABILITY, {}).get("verifyOnly"):
        raise NotAllowed("Visitor checks cannot change the branch ledger.")
    stale = not _valid_callback(job, answer.get("setup"))
    directory_result = (answer.get("result") or {}).get("directory")
    if (not stale and directory_jobs.is_design(job.request) and directory_result
            and (not isinstance(directory_result, dict) or directory_result.get("attempt") != job.attempts
                 or not directory_jobs.matches_job(job, directory_result))):
        raise NotAllowed("This result is for a different website or worker attempt.")
    if stale and legacy_host.waiting(job):
        # The flag may have changed while a previous worker held the lease.
        legacy_host.finish(job, {})
        return
    if stale:
        # An already merged external effect must survive a concurrent access loss.
        if kind == WebsiteJob.PUBLISH:
            _save_landed(job, answer.get("changes") or ())
        link = (job.link or directory_jobs.sent(job).get("link", "")) if kind == WebsiteJob.PUBLISH else ""
        answer = {"state": WebsiteJob.CANCELLED, "result": {"look_again": True}, "link": link, "usd": answer.get("usd")}
    elif job.request.get("reconcileOnly"):
        _save_landed(job, answer.get("changes") or ())
        answer = {**answer, "changes": []}
    elif _is_unwanted(job):
        answer = {"state": WebsiteJob.CANCELLED, "usd": answer.get("usd")}
    list_of_changes.save(job.connection_id, answer.get("changes") or (), directory=directory_jobs.is_design(job.request),
                         packages=job.request.get("articles") or (),
                         native=job.request.get("requires_article_native") is True)
    if kind == WebsiteJob.REMOVE or any(change.get("state") == WebsiteChange.TAKEN_BACK for change in answer.get("changes") or ()):
        directory_jobs.withdrawn(website)
    connected = kind == WebsiteJob.CONNECT and answer.get("state") == WebsiteJob.DONE and job.request.get("quick_answers") is True
    _save_setup(job.connection_id, _observations(job, answer.get("setup")), connected=connected, components=connected and job.request.get("article_components") is True,
                native=_native_reader(job))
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
    if PICTURES in job.about and job.state in _WAITS_FOR_A_PERSON:
        job.state = WebsiteJob.CANCELLED        # Nobody has to do anything about it. Somebody looks again another day.
    if job.state in ENDED:
        _end(job, job.state)
    _save(job)
    if directory_jobs.is_design(job.request):
        if kind == WebsiteJob.CONNECT and not stale:
            directory_jobs.prepared(job)
        elif kind == WebsiteJob.PUBLISH:
            directory_jobs.observed(job)
    transaction.on_commit(partial(registry.follow, website))
    if job.state in ENDED:
        older.follow(job)
        if THERE_AGAIN not in job.about:
            _what_came_back(website)            # Nobody else waited for that as long as this job was about it.
    if job.state == WebsiteJob.DONE:
        if kind == WebsiteJob.CONNECT:
            from content_factory import article_pictures

            transaction.on_commit(partial(article_pictures.website_connected, website), robust=True)
        if kind == WebsiteJob.CONNECT and (plan := job.request.get(destination.CAPABILITY)) and plan.get("githubV1"):
            from .connection_events import record
            from .directory_page import stamp

            # Bind this completed run to the actual change it prepared. A later
            # worker cannot re-use the pictures with another page of the same site.
            setup = WebsiteSetup.objects.select_for_update().filter(pk=website).only("facts").first()
            if setup:
                keys = [each["id"] for each in answer.get("changes") or () if each.get("kind") == WebsiteChange.SETUP]
                page = WebsiteChange.objects.filter(connection_id=website, pk__in=keys, kind=WebsiteChange.SETUP,
                                                    state=WebsiteChange.WAITING).defer("contents").last()
                setup.facts[destination.PAGE_PROOF] = stamp(page) if page else ""
                setup.save(update_fields=["facts"])
            result = ((answer.get("setup") or {}).get("facts") or {}).get("comparison")
            observed = result.get("state") if isinstance(result, dict) else None
            record("private_result", organization=job.connection.organization_id, user=job.asked_by_id,
                   target=plan.get("targetRevision"), outcome=observed if observed in ("differs", "match") else "unknown")
        _go_on_with_the_others(job)
        if kind == WebsiteJob.DISCONNECT:
            ending.end(job)


def _save_landed(job, changes):
    """On a stale release, preserve only branch evidence for entries on its original request."""
    ids = {str(row.pk) for row in WebsiteChange.objects.filter(connection_id=job.connection_id).only("pk", "article_id", "article_version")
           if of_setup(row.pk) in job.about or of_article(row.article_id, row.article_version) in job.about}
    if plan := job.request.get(CAPABILITY):
        ids.intersection_update({plan.get("articlesPage"), (plan.get("checked") or {}).get("entry")})
    landed = [{"id": item["id"], "state": WebsiteChange.LIVE, "landed": item["landed"]} for item in changes
              if item.get("id") in ids and item.get("state") == WebsiteChange.LIVE and (item.get("landed") or {}).get("commit")]
    list_of_changes.save(job.connection_id, landed, directory=True)


def _valid_callback(job, update):
    if not directory_jobs.is_design(job.request):
        if job.kind in (WebsiteJob.CONNECT, WebsiteJob.CHECK, WebsiteJob.PUBLISH):
            record = WebsiteSetup.objects.filter(pk=job.connection_id).only("facts").first()
            return not directory_jobs.protected(record)
        return True
    if not job.lease_until or job.lease_until <= timezone.now():
        raise Lost
    if update and update.get("branch"):
        raise NotAllowed("Choose the branch of this website before preparing it.")
    if update and (job.request.get("reconcileOnly") or job.request[CAPABILITY].get("verifyOnly")):
        raise NotAllowed("Read-only verification cannot change website settings.")
    setup = WebsiteSetup.objects.filter(pk=job.connection_id).only("facts").first()
    return directory_jobs.valid_target(job, job.connection, setup) and not is_ending(job)


def _what_came_back(connection_id) -> None:
    from . import publishing                    # It needs the queue.

    transaction.on_commit(partial(publishing.wait_for_visitors, connection_id))


def _observations(job, setup):
    """A worker may report a branch mismatch, never silently change the selected target."""
    if setup and job.request.get(destination.CAPABILITY):
        return {key: value for key, value in setup.items() if key != "branch"}
    return setup


def _is_unwanted(job: WebsiteJob) -> bool:
    """The founder has said that it is another folder or another branch. What this job still finds out is about the wrong
    website. Only connecting and seeing a design are like that: anything else that was done really happened."""
    if job.kind not in (WebsiteJob.CONNECT, WebsiteJob.CHECK):
        return False
    if is_ending(job):
        return True
    scope = job.request.get(destination.CAPABILITY)
    return bool(scope and scope.get("githubV1") and (scope.get("targetRevision") != authority.revision(job.connection)
                           or not destination.fresh_grant(job.connection)))


def _go_on_with_the_others(job: WebsiteJob) -> None:
    """Several articles were asked for, and some could not go in with the rest. Each of those stays asked for, as a job of
    its own: there it can be mended without holding anything up. One that was alone already needs a person."""
    if directory_jobs.is_design(job.request):
        return
    packages = _packages(job.request)
    why = {str(each.get("article_id")): str(each.get("why") or "") for each in job.result.get("left_out") or ()}
    how = {} if len(packages) > 1 else {"state": WebsiteJob.NEEDS_US, "problem": "needs_a_person"}
    for article_id, package in packages:
        if article_id in why:
            WebsiteJob.objects.create(connection_id=job.connection_id, kind=job.kind, about=[of_article(article_id, package["version"])],
                                      request={**job.request, "articles": [package]}, problem_words=why[article_id][:4000],
                                      asked_by_id=job.asked_by_id, **how)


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
    """Our own side failed. It is tried again, with longer and longer pauses, and then a person looks at it. GitHub may say
    how long to wait (``again_in``), and it wants that to grow as well when it says so again."""
    job.problem_words = words[:4000]
    if job.attempts >= MOST_FAILURES and PICTURES in job.about:
        _end(job, WebsiteJob.CANCELLED)
    elif job.attempts >= MOST_FAILURES:
        job.state, job.problem, job.link, job.not_before = WebsiteJob.NEEDS_US, "our_machine", "", None
    else:
        pause = max(PAUSES[min(max(job.attempts, 1), len(PAUSES)) - 1], _seconds(again_in or 0))
        job.state, job.not_before = WebsiteJob.QUEUED, timezone.now() + pause


def _end(job: WebsiteJob, state: str) -> None:
    job.state, job.ended_at, job.saved, job.not_before = state, timezone.now(), {}, None


def _save(job: WebsiteJob) -> None:
    job.lease_until, job.stop = None, ""
    job.save(update_fields=["state", "saved", "usd", "result", "problem", "problem_words", "link", "attempts", "not_before", "lease_until", "stop",
                            "ended_at", "updated_at"])


def _native_reader(job: WebsiteJob) -> bool:
    """Only a negotiated native trial or a native lease can depend on the new program interface."""
    return job.request.get("requires_article_native") is True or (job.kind == WebsiteJob.CONNECT and job.request.get("offered_article_native") is True)


def _save_setup(connection_id, setup: Optional[Mapping[str, Any]], *, connected: bool = False, components: bool = False, native: bool = False) -> None:
    """What a worker learnt about a website. Only what it sends is changed. ``branch`` is the one their host puts online."""
    if not setup:
        return
    if branch := setup.get("branch"):
        WebsiteConnection.objects.filter(pk=connection_id).update(branch=str(branch)[:255], updated_at=timezone.now())
    row = WebsiteSetup.objects.select_for_update().defer("look").filter(pk=connection_id).first()
    if row is None:
        raise NotAllowed("This website is not looked after here any more")
    fields = ["updated_at"]
    # Remember a program's runtime independently of its design proof. A look refresh
    # can retire a proof without removing the calls to article.styled or article.elements.
    reader = native if "method" in setup else presentation.native_program(row)
    look = list_of_changes.read_bytes(setup["look"], most=_MOST_LOOK) if setup.get("look") else None
    if "method" not in setup and presentation.supported(row.method):
        # A new commit containing only our own articles isn't a design change.
        # A fresh capture can confirm the same page. It can never enrol a new one.
        before = (row.facts.get("look_of") or {}).get("their_code")
        after = ((setup.get("facts") or {}).get("look_of", row.facts.get("look_of")) or {}).get("their_code")
        unchanged = before == after
        if "look" in setup:
            unchanged = presentation.same_look(row.look, look)
            if unchanged:
                look = row.look  # The original bytes identify the look on pinned articles.
        if not before or not after or not unchanged or "branch" in setup:
            setup = {**setup, "method": presentation.plain(row.method)}
    for name in _SETUP:
        if name not in setup:
            continue
        value = setup[name]
        if name == "facts":
            value = {**row.facts, **{k: v for k, v in (value or {}).items() if k not in (
                "requires_article_native", destination.PRIVATE, destination.PAGE_PROOF, "_directory_v1")}}
        elif name == "method":
            # An in-flight two-capability lease may finish its ordinary catalogue trial,
            # but cannot retrospectively acquire the right to register a native design.
            allowed = components and (native or not presentation.supports_native(value))
            value = presentation.proved_method(setup, connected=connected, components=allowed)
            row.method_version += 1
            fields.append("method_version")
        elif name == "look":
            value = look
        elif name == "prepared_at":
            value = parse_datetime(str(value)) if value else None
        elif name == "prepared_commit":
            value = str(value or "")
        setattr(row, name, value)
        fields.append(name)
    if "method" in setup:
        if row.method and (reader or presentation.supports_native(row.method)):
            row.facts["requires_article_native"] = True
        else:
            row.facts.pop("requires_article_native", None)
        if "facts" not in fields:
            fields.append("facts")
    row.save(update_fields=fields)


# --- what the worker gets -----------------------------------------------------------------------------------------

def _with_its_website(job: WebsiteJob, connection, setup, rows, request) -> Dict[str, Any]:
    # Directory checks and releases use the exact request checked before leasing.
    # Legacy discovery belongs on connection, never on a reviewed article check.
    if not directory_jobs.is_design(request) or job.kind not in (WebsiteJob.CHECK, WebsiteJob.PUBLISH):
        request = {**request, **older.look_back(job, connection, setup, rows)}
    return {"id": str(job.pk), "kind": job.kind, "request": request, "saved": job.saved, "attempts": job.attempts, "problem": job.problem,
            "website": about(connection, setup), "setup": _setup(setup), "author": author(job, connection),
            "changes": [list_of_changes.sent(row, contents=row.state in (WebsiteChange.WAITING, WebsiteChange.PUBLISHING)) for row in rows],
            "others": [{"id": str(other.pk), "kind": other.kind, "state": other.state} for other in unfinished(connection) if other.pk != job.pk]}


def _as_live(job: WebsiteJob, live: Iterable[WebsiteChange]) -> Dict[str, Any]:
    """``live``: the articles this job has a newer version of, as they are on the website now. The worker needs both, so that
    a page keeps its address and what the founder changed around it. One that went there before we kept them is left out."""
    asked = {name for name, _ in _packages(job.request)}
    versions = {row.article_id: row.article_version for row in live if row.article_id in asked}
    found = {}
    for article_id, version in versions.items():
        brought = WebsiteJob.objects.filter(connection_id=job.connection_id, about__contains=[of_article(article_id, version)])
        for request in brought.order_by("-created_at").values_list("request", flat=True)[:1]:
            found.update({name: package for name, package in _packages(request) if (name, package.get("version")) == (article_id, version)})
    return {"live": found} if found else {}


def _packages(request: Mapping[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """The articles a job was asked to bring, each with its id."""
    return [(str(package["article_id"]), package) for package in request.get("articles") or () if package.get("article_id")]


def about(connection, setup: Optional[WebsiteSetup]) -> Dict[str, str]:
    """Which website it is: its repository, its branch, the folder of its app, the address visitors know, and the one the
    founder ``typed``, which may lead somewhere else by now."""
    return {"id": str(connection.pk), "repository": connection.github_repo, "branch": connection.branch, "app_folder": connection.app_root,
            "address": address_of(connection, setup), "typed": address_of(connection, None)}


def address_of(connection, setup: Optional[WebsiteSetup]) -> str:
    """Where visitors end up, once we have seen it. Until then what the founder typed."""
    address = (setup.facts.get("address") if setup else "") or connection.site_url or connection.organization.domain or ""
    return address if not address or "://" in address else f"https://{address}"


def _setup(setup: Optional[WebsiteSetup]) -> Optional[Dict[str, Any]]:
    if setup is None:
        return None
    facts = {key: value for key, value in setup.facts.items() if key not in (
        "requires_article_native", destination.PRIVATE, destination.PAGE_PROOF, "_directory_v1")}
    return {"facts": facts, "method": setup.method, "method_version": setup.method_version, "notes": setup.notes,
            "prepared_commit": setup.prepared_commit, "prepared_at": setup.prepared_at.isoformat() if setup.prepared_at else None}


def author(job: WebsiteJob, connection) -> Dict[str, str]:
    """Whose GitHub name our commits carry: whoever pressed, or else whoever connected the website. A host like Vercel
    only builds a private repository's commit when its author may open the project there. Connecting GitHub again renews it."""
    from integrations.models import GitHubInstallation

    names = dict(GitHubInstallation.objects.filter(installation_id=connection.installation_id).exclude(github_user_name="")
                 .values_list("user_id", "github_user_name"))
    return {"login": names.get(job.asked_by_id) or names.get(connection.authorized_by_id) or ""}
