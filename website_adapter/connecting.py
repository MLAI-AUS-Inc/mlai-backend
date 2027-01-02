"""From GitHub's sign-in to a website that is ready for articles.

A founder signs in on GitHub and presses nothing else: as soon as we know which repository it is, the work is in the
queue. Whatever they do after that comes here too: they choose another folder, correct the address, tell us what isn't
right, or ask for another go. ``WebsiteConnection`` stays the only place that says which website it is.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from content_factory.models import OrganizationContentConfig
from content_factory.website_contract import WebsiteAuthorityError, safe_repository_path
from content_factory.website_models import WebsiteConnection

from . import authority, directory_jobs, ending, is_leaving, legacy_host, on_new_path, older, queue
from .changes import is_in_their_code, what_is_on
from .models import WebsiteChange, WebsiteJob, WebsiteSetup
from .words import CHOOSE

_CONNECTED, _DISCONNECTED = WebsiteConnection.State.CONNECTED, WebsiteConnection.State.DISCONNECTED
#: What a founder said about their website counts until they say something else.
_KEPT = ("app_folder", "branch", "note")
_HOST = re.compile(r"([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
_NO_BRANCH = re.compile(r"^[-/]|[/.]$|\.lock$|\.\.|@\{|[\\ ~^:?*\[\x00-\x1f]")         # What Git doesn't take as the name of one.
_LEAVING = "Your website is being disconnected. You can connect it again after that."


class CantConnect(Exception):
    """Nothing was changed. ``words`` are what the founder reads."""

    def __init__(self, words: str, status: int = 409, *, code="") -> None:
        super().__init__(words)
        self.words, self.status = words, status
        self.code = code or {400: "invalid_choice", 403: "permission_denied", 429: "try_later", 503: "github_unavailable"}.get(status, "website_changed")


class Taken(CantConnect):
    """Another startup has this repository."""

    WORDS = "This code is connected to another startup on MLAI already. If that one is yours too, go on there. If not, choose another website, or write to us."


# --- a repository is chosen ----------------------------------------------------------------------------------------

def begin(connection, user, **said) -> None:
    """A founder just chose this repository. Its website is ours from now on, and the work is asked for."""
    if _taken(connection):
        raise Taken(Taken.WORDS)
    start_over(connection, user, **said)


def _taken(connection) -> bool:
    """With two lists of changes for one place in the code, neither could take its own out again. A website from before this app
    that holds nothing of ours stands in nobody's way."""
    same = Q(github_repo__iexact=connection.github_repo)
    if connection.repository_id is not None:            # A very old one only has a name.
        same |= Q(repository_id=connection.repository_id)
    others = WebsiteConnection.objects.filter(same).exclude(organization=connection.organization_id).exclude(state=_DISCONNECTED)
    held = (on_new_path(each) or is_leaving(each) or older.may_hold_ours(each) for each in others)
    named = OrganizationContentConfig.objects.filter(website_connection=None, github_repo__iexact=connection.github_repo)       # From before there were connections.
    return any(held) or older.published(named.exclude(organization=connection.organization_id).values("organization")).exists()


@transaction.atomic
def _bring_over(connection, user) -> None:
    """A website from before this app begins here. What the older setup knew about it is forgotten. Our articles stay on it, and the
    work that begins now finds them first."""
    ending.lock(connection.pk)
    older.forget_setup(OrganizationContentConfig.objects.get(website_connection=connection))
    connection.state, connection.disconnected_at, connection.generation = _CONNECTED, None, connection.generation + 1
    connection.save(update_fields=["state", "disconnected_at", "generation", "updated_at"])
    begin(connection, user)


@transaction.atomic
def linked_again(connection, user, *, branch: str, changed: bool = False) -> None:
    """The founder chose the repository of their website once more, or went through GitHub for it. What waited for that goes on.
    After a disconnect it is as new, and so is a website from before this app. ``branch`` is the one GitHub shows first, for
    when ours isn't there any more."""
    was = connection.state
    if was == WebsiteConnection.State.PAUSED or (connection.capabilities or {}).get("paused_before_loss"):
        connection.state, connection.disconnected_at = WebsiteConnection.State.PAUSED, None
        authority.remember(connection, paused=False)
        connection.save(update_fields=["state", "disconnected_at", "capabilities", "updated_at"])
        return
    if not on_new_path(connection):
        return _bring_over(connection, user)
    if was != _CONNECTED:
        connection.state, connection.disconnected_at, connection.generation = _CONNECTED, None, connection.generation + 1
        connection.save(update_fields=["state", "disconnected_at", "generation", "updated_at"])
    lost = any(job.problem == CHOOSE for job in queue.unfinished(connection)) and branch != connection.branch
    if (was != _DISCONNECTED and any(job.kind in (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT)
                                     for job in queue.unfinished(connection))):
        queue.look_now(WebsiteJob.objects.filter(connection=connection, problem="reconnect_github"))
        return
    if lost and holds_ours(connection):
        raise CantConnect("Check the previous version of your code before reconnecting this website.")
    if was == _DISCONNECTED or lost:
        connection.branch = branch
        connection.save(update_fields=["branch", "updated_at"])
    if was == _DISCONNECTED or lost or changed or (was != _CONNECTED and authority.protected(connection)):
        start_over(connection, user)
    else:
        press(connection, user)


def make_room(connection) -> None:
    """The founder chose another repository. What we began in this one ends, unless something of ours is in its code. Who
    disconnected and kept our articles has decided about that."""
    queue.lock(connection.pk)
    ensure_idle(connection, replacing=True)
    if connection.state != _DISCONNECTED and holds_ours(connection):
        raise CantConnect(f"Your articles are still in {connection.github_repo}. Disconnect this website first, and we take them out cleanly. "
                          "Then choose the other one.")
    _clear(queue.unfinished(connection, locked=True), connection)


@transaction.atomic
def start_over(connection, user, **said: Any) -> None:
    """Find out everything about a website from the start. What is in its code already stays on the list of changes."""
    queue.lock(connection.pk)
    jobs = queue.unfinished(connection, locked=True)
    if any(job.kind == WebsiteJob.DISCONNECT for job in jobs):
        raise CantConnect(_LEAVING)
    record = WebsiteSetup.objects.filter(pk=connection.pk).only("facts").first()
    if directory_jobs.protected(record) and not _all_delivered(connection, jobs):
        raise CantConnect("An earlier change is still on its way into your website's code. Wait for that one first, then try again.")
    ensure_idle(connection)
    connection.configuration_version += 1
    authority.remember(connection)
    connection.save(update_fields=["configuration_version", "capabilities", "updated_at"])
    if directory_jobs.is_design(said):
        # Selecting a page or requesting a design change starts a new setup.
        # Retain the reviewed source proposal but bind the new job to this generation.
        plan = said["directory_v1"]
        said["directory_v1"] = {**plan, "targetRevision": directory_jobs.target(connection)}
    _clear([job for job in jobs if job.kind != WebsiteJob.REMOVE], connection)          # What they asked to take off goes first.
    WebsiteSetup.objects.update_or_create(connection=connection, defaults={
        "facts": directory_jobs.restart(record, connection), "method": {}, "method_version": 0, "look": None, "notes": "", "prepared_commit": "", "prepared_at": None})
    _ask(connection, user, **said)


def _all_delivered(connection, jobs: Iterable[WebsiteJob]) -> bool:
    """Whether everything that is being published is in the founder's branch already, so that no job has anything left to write. What is
    left is looking whether visitors see it, and that may take for ever where the host doesn't follow their code. It is no reason to
    refuse them: the list of changes keeps what went in, and the work that begins now finds it there."""
    publishing = [job for job in jobs if job.kind == WebsiteJob.PUBLISH]
    if not publishing:
        return True
    rows = what_is_on(WebsiteChange.objects.filter(connection=connection).defer("contents", "checked"))
    there = {queue.of_setup(row.pk) if row.kind == WebsiteChange.SETUP else queue.of_article(row.article_id, row.article_version)
             for row in rows if row.landed.get("commit")}
    return all((job.state != WebsiteJob.WORKING or _only_looks(job)) and job.result.get("merged") is True
               and bool(job.about) and there.issuperset(job.about) for job in publishing)


def _only_looks(job: WebsiteJob) -> bool:
    """A worker that was sent to open a page never writes, so nobody has to wait for it."""
    return job.kind == WebsiteJob.PUBLISH and legacy_host.MARK in job.request


def _clear(jobs: Iterable[WebsiteJob], connection) -> None:
    """None of these goes on, and nothing waits to be put on the website."""
    for job in jobs:
        queue.stop(job)
    WebsiteChange.objects.filter(connection=connection, state=WebsiteChange.WAITING).update(state=WebsiteChange.DROPPED, updated_at=timezone.now())


def _ask(connection, user, **said: Any) -> None:
    """Ask for the work, or give the one that waits another go."""
    last = WebsiteJob.objects.filter(connection=connection, kind=WebsiteJob.CONNECT).order_by("-created_at").values_list("request", flat=True).first() or {}
    request = {**{name: last[name] for name in _KEPT if name in last}, **said, "pressed": {"by": user.pk, "at": timezone.now().isoformat()}}
    request = directory_jobs.prepare(connection, request)
    job = queue.ask(connection, WebsiteJob.CONNECT, request=request, user=user)
    if "directory_v1" in request:
        directory_jobs.enqueue_connect(job)
    queue.again(job, request=request, user=user)


def _carry_on(connection, user, **said: Any) -> None:
    """The founder did something about the website as a whole. What waits for that looks again, and when the website was
    never ready it gets another go. On a ready one only what they ``said`` is looked at."""
    queue.look_now(WebsiteJob.objects.filter(connection=connection, problem__in=queue.WHOLE_WEBSITE))
    ready = WebsiteSetup.objects.filter(connection=connection, method_version__gt=0).exists()
    leaving = any(job.kind == WebsiteJob.DISCONNECT for job in queue.unfinished(connection))
    if not leaving and (said or not ready):
        _ask(connection, user, **(said if ready else {}))


def holds_ours(connection) -> bool:
    """Whether something we made is in the founder's code. In a website from before this app it may be there until somebody has looked."""
    rows = list(WebsiteChange.objects.filter(connection=connection).defer("contents", "checked"))
    if is_in_their_code(rows):
        return True
    facts = WebsiteSetup.objects.filter(connection=connection).values_list("facts", flat=True).first() or {}
    return older.is_unseen(connection, facts, rows)


# --- what the founder says after that ------------------------------------------------------------------------------

def ensure_idle(connection, *, replacing=False):
    """A worker may be between an acknowledged write and reporting its result."""
    for job in queue.unfinished(connection, locked=True):
        if job.kind == WebsiteJob.DISCONNECT and replacing:
            raise CantConnect(_LEAVING)
        if job.kind == WebsiteJob.REMOVE and replacing:
            raise CantConnect("Finish removing the existing website changes before switching.")
        if job.kind in (WebsiteJob.PUBLISH, WebsiteJob.REMOVE, WebsiteJob.DISCONNECT) and job.state == WebsiteJob.WORKING and not _only_looks(job):
            raise CantConnect("A website change is still in progress. Check again once it finishes.")
    if WebsiteChange.objects.filter(connection=connection, state=WebsiteChange.PUBLISHING).exists():
        raise CantConnect("We need to check an earlier website change before continuing.")


def validate(*, folder=None, branch="", address="", note=""):
    """Validate the complete submission before changing any records."""
    fields = {}
    if folder is not None:
        fields["folder"] = _folder(folder)
    if branch:
        fields["branch"] = _branch(branch)
    if address:
        fields["address"] = _public(address)
    if note:
        fields["note"] = note[:1000]
    return fields


@transaction.atomic
def press(connection, user, *, folder: Optional[str] = None, branch: str = "", address: str = "", note: str = "",
          recheck: bool = False) -> None:
    options = validate(folder=folder, branch=branch, address=address, note=note)
    if older.begins_here(connection):
        if connection.state == WebsiteConnection.State.PAUSED:
            raise CantConnect("Resume publishing before preparing the site again.")
        if "address" in options:
            if holds_ours(connection) and _public(connection.site_url) != options["address"]:
                raise CantConnect("Review the existing website changes before switching.")
            connection.site_url = options["address"]
            connection.save(update_fields=["site_url", "updated_at"])
        _bring_over(connection, user)
    if not on_new_path(connection):
        raise CantConnect("Connect GitHub first.")
    queue.lock(connection.pk)
    connection.refresh_from_db()
    if connection.state != _CONNECTED:
        raise CantConnect("Reconnect GitHub or resume publishing first.")
    changed = {}
    if folder is not None and (options["folder"] != connection.app_root or not connection.capabilities.get("folder_chosen")):
        changed = {"app_folder": options["folder"], "note": ""}
        connection.app_root = options["folder"]
        authority.remember(connection, folder_chosen=True)
    if note:
        changed["note"] = options["note"]
    if branch and options["branch"] != connection.branch:
        changed["branch"] = connection.branch = options["branch"]
    new_url = options.get("address", connection.site_url)
    moved = authority.address_changed(connection)
    if moved and "address" not in options:
        raise CantConnect("Your startup address changed. Check the full website address first.")
    if moved or changed or new_url != connection.site_url:
        if (changed or new_url != connection.site_url) and holds_ours(connection):
            raise CantConnect("Your website already has published changes. Review removal or contact support before switching.",
                              code="replacement_locked")
        ensure_idle(connection, replacing=True)
        if new_url != connection.site_url or moved or "app_folder" in changed or "branch" in changed:
            connection.capabilities.pop("automatic_match", None)
        connection.site_url = new_url
        authority.remember(connection, address_reviewed=True)
        connection.save(update_fields=["app_root", "branch", "site_url", "capabilities", "updated_at"])
        start_over(connection, user, **changed)
    elif recheck:
        from . import directory

        if not directory.look_again(connection, user):
            start_over(connection, user)
    else:
        _carry_on(connection, user)


def _folder(typed: str) -> str:
    try:
        folder = safe_repository_path(typed.strip().strip("/"), allow_empty=True)
    except WebsiteAuthorityError:
        folder = None
    if folder is None or len(folder) > 500:
        raise CantConnect("Write the folder as it is on GitHub, for example apps/web.", 400)
    return folder


def _branch(typed: str) -> str:
    branch = typed.strip()
    if not branch or len(branch) > 255 or _NO_BRANCH.search(branch):
        raise CantConnect("Write the name as it is on GitHub, for example main.", 400)
    return branch


def _public(typed: str) -> str:
    """An address as a founder types it, when it can be a website that everybody can open."""
    try:
        found = urlsplit(typed.strip() if "://" in typed else f"https://{typed.strip()}")
        host = (found.hostname or "").encode("idna").decode()
    except (ValueError, UnicodeError):
        host = ""
    if (not _HOST.fullmatch(host) or found.netloc.lower() != found.hostname or found.scheme not in ("http", "https")
            or len(typed) > 500 or found.query or found.fragment or any(c.isspace() or ord(c) < 32 or c == "\\" for c in typed.strip())
            or "//" in found.path or "%" in found.path or {".", ".."}.intersection(found.path.split("/"))):
        raise CantConnect("That is not the address of a website. It looks like example.com.", 400)
    return f"https://{host}{found.path.rstrip('/')}"
