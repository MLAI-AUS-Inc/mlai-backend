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

from . import directory_jobs, ending, is_leaving, on_new_path, older, queue
from .changes import is_in_their_code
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

    def __init__(self, words: str, status: int = 409) -> None:
        super().__init__(words)
        self.words, self.status = words, status


class Taken(CantConnect):
    """Another startup has this repository."""

    WORDS = "This code is connected to another startup on MLAI already. If that one is yours too, go on there. If not, choose another website, or write to us."


# --- a repository is chosen ----------------------------------------------------------------------------------------

def begin(connection, user) -> None:
    """A founder just chose this repository. Its website is ours from now on, and the work is asked for."""
    if _taken(connection):
        raise Taken(Taken.WORDS)
    start_over(connection, user)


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
def linked_again(connection, user, *, branch: str) -> None:
    """The founder chose the repository of their website once more, or went through GitHub for it. What waited for that goes on.
    After a disconnect it is as new, and so is a website from before this app. ``branch`` is the one GitHub shows first, for
    when ours isn't there any more."""
    if not on_new_path(connection):
        return _bring_over(connection, user)
    was = connection.state
    if was != _CONNECTED:
        connection.state, connection.disconnected_at, connection.generation = _CONNECTED, None, connection.generation + 1
        connection.save(update_fields=["state", "disconnected_at", "generation", "updated_at"])
    lost = any(job.problem == CHOOSE for job in queue.unfinished(connection)) and branch != connection.branch
    if was == _DISCONNECTED or lost:
        connection.branch = branch
        connection.save(update_fields=["branch", "updated_at"])
    if was == _DISCONNECTED or lost and not holds_ours(connection):
        start_over(connection, user)
    else:
        press(connection, user)


def make_room(connection) -> None:
    """The founder chose another repository. What we began in this one ends, unless something of ours is in its code. Who
    disconnected and kept our articles has decided about that."""
    queue.lock(connection.pk)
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
    if directory_jobs.protected(record) and any(job.kind == WebsiteJob.PUBLISH for job in jobs):
        raise CantConnect("Resolve the pending publication before changing this website.")
    _clear([job for job in jobs if job.kind != WebsiteJob.REMOVE], connection)          # What they asked to take off goes first.
    WebsiteSetup.objects.update_or_create(connection=connection, defaults={
        "facts": directory_jobs.restart(record, connection), "method": {}, "method_version": 0, "look": None, "notes": "", "prepared_commit": "", "prepared_at": None})
    _ask(connection, user, **said)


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

@transaction.atomic
def press(connection, user, *, folder: Optional[str] = None, branch: str = "", address: str = "", note: str = "") -> None:
    """Another go, with what the founder says about their website. Another folder or branch may hold another website, and
    ``note`` says in their own words what isn't right. Each of these begins from the start."""
    if older.begins_here(connection):
        _bring_over(connection, user)
    if not on_new_path(connection) or connection.state != _CONNECTED:
        raise CantConnect("Connect GitHub first.")
    queue.lock(connection.pk)
    connection.refresh_from_db()
    said, ours = {}, holds_ours(connection)
    protected = directory_jobs.protected(WebsiteSetup.objects.filter(pk=connection.pk).only("facts").first())
    before = connection.branch
    if folder is not None:
        said = {"app_folder": _folder(folder), "note": ""}
        connection.app_root = said["app_folder"]
    if note:
        said["note"] = note[:1000]
    if said and ours:
        raise CantConnect("Your articles are on your website already. Disconnect it first, and we take them out cleanly. Then connect it again.")
    if branch and _branch(branch) != connection.branch:
        connection.branch = _branch(branch)
        if not ours:                            # With our work on it, the branch has another name now.
            said["branch"] = connection.branch
    if address:
        connection.site_url = _public(address)
        setup = WebsiteSetup.objects.select_for_update().only("facts").get(connection=connection)
        setup.facts = {**setup.facts, "address": "", "live_differs": None}          # Where it leads is found out again.
        setup.save(update_fields=["facts", "updated_at"])
        for job in queue.unfinished(connection):
            if job.kind == WebsiteJob.CONNECT:
                queue.stop(job, for_now=True)           # It goes on from where it is, and then knows the new one.
    connection.save(update_fields=["app_root", "branch", "site_url", "updated_at"])
    if protected and (address or connection.branch != before):
        # A stored method is never evidence for a newly selected site.
        if ours and any(job.kind == WebsiteJob.PUBLISH for job in queue.unfinished(connection)):
            raise CantConnect("Resolve the pending publication before correcting this website.")
        said["branch"] = connection.branch
    if said:
        start_over(connection, user, **said)
    else:
        _carry_on(connection, user, **({"only": "address"} if address else {}))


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
    except ValueError:
        host = ""
    if not _HOST.fullmatch(host) or found.netloc.lower() != found.hostname or found.scheme not in ("http", "https") or len(typed) > 500:
        raise CantConnect("That is not the address of a website. It looks like example.com.", 400)
    return f"https://{host}{found.path.rstrip('/')}"
