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
from content_factory.website_connections import contract_for, transition_connection, valid_branch
from content_factory.website_contract import WebsiteAuthorityError, safe_repository_path
from content_factory.website_models import WebsiteConnection

from . import access, comes_here, is_leaving, on_new_path, older, queue
from .changes import what_is_on
from .models import WebsiteChange, WebsiteJob, WebsiteSetup
from .words import CHOOSE

_CONNECTED, _REVOKED, _DISCONNECTED = (WebsiteConnection.State[name] for name in ("CONNECTED", "REVOKED", "DISCONNECTED"))
#: What a founder said about their website counts until they say something else.
_KEPT = ("app_folder", "branch", "note")
_HOST = re.compile(r"([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
#: Buttons of older apps that mean: get it ready. The others that mean another go only look at what there is, and one of them
#: is sent without a press.
_GET_READY = frozenset({"prepare", "reconnect"})
_TRY_AGAIN = _GET_READY | {"verify", "verify-access", "reconcile", "readiness-check"}
_OLDER_SETUP = _GET_READY | {"reset"}           # What would begin the older setup once more.
NEWER = "MLAI looks after this website in a newer way now. Update your app to see it."
TAKING_OFF = "MLAI is still taking articles off your website. Come back when that is done."
_LEAVING = "Your website is being disconnected. You can connect it again after that."


class CantConnect(WebsiteAuthorityError):
    """Nothing was changed. ``words`` are what the founder reads, on the older screens as well."""

    def __init__(self, words: str, status: int = 409) -> None:
        super().__init__("website_connection_changed", words, status=status)
        self.words, self.args = words, (words,)         # The older list of failures has its own words for this code.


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
    held = (on_new_path(each) or is_leaving(each) or not comes_here(each) or older.may_hold_ours(each) for each in others)
    named = OrganizationContentConfig.objects.filter(website_connection=None, github_repo__iexact=connection.github_repo)       # From before there were connections.
    return any(held) or older.published(named.exclude(organization=connection.organization_id).values("organization")).exists()


@transaction.atomic
def _bring_over(connection, user) -> None:
    """What the older code still has on its way for it ends, as when a founder connects the same website again. A draft that
    waits for them stays, and their daily research goes on. Our articles stay on the website, and the work that begins now
    finds them first."""
    config = OrganizationContentConfig.objects.get(website_connection=connection)
    daily = config.daily_discovery_enabled
    transition_connection(config, action="reconnect", expected=contract_for(connection), verified_reconnect=True, keep_drafts=True)
    OrganizationContentConfig.objects.filter(pk=config.pk).update(daily_discovery_enabled=daily)
    connection.refresh_from_db()
    begin(connection, user)


@transaction.atomic
def linked_again(connection, user, *, branch: str) -> None:
    """The founder chose the repository of their website once more, or went through GitHub for it. What waited for that goes on.
    After a disconnect it is as new, and so is a website from before this app. ``branch`` is the one GitHub shows first, for
    when ours isn't there any more."""
    if not comes_here(connection):
        raise CantConnect(TAKING_OFF)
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
    _clear([job for job in jobs if job.kind != WebsiteJob.REMOVE], connection)          # What they asked to take off goes first.
    WebsiteSetup.objects.update_or_create(connection=connection, defaults={
        "facts": {}, "method": {}, "method_version": 0, "look": None, "notes": "", "prepared_commit": "", "prepared_at": None})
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
    queue.again(queue.ask(connection, WebsiteJob.CONNECT, request=request, user=user), request=request, user=user)


def _carry_on(connection, user, **said: Any) -> None:
    """The founder did something about the website as a whole. What waits for that looks again, and when the website was
    never ready it gets another go. On a ready one only what they ``said`` is looked at."""
    queue.look_now(WebsiteJob.objects.filter(connection=connection, problem__in=queue.WHOLE_WEBSITE))
    ready = WebsiteSetup.objects.filter(connection=connection, method_version__gt=0).exists()
    leaving = any(job.kind == WebsiteJob.DISCONNECT for job in queue.unfinished(connection))
    if not leaving and (said or not ready):
        _ask(connection, user, **(said if ready else {}))


def holds_ours(connection) -> bool:
    """Whether something we made is in the founder's code, or may be on its way there at this moment. In a website from before
    this app it also may be there until somebody has looked."""
    rows = list(WebsiteChange.objects.filter(connection=connection).defer("contents", "checked"))
    if any(row.state == WebsiteChange.PUBLISHING for row in rows) or any(row.made.get("files") for row in what_is_on(rows)):
        return True
    facts = WebsiteSetup.objects.filter(connection=connection).values_list("facts", flat=True).first() or {}
    return older.is_unseen(connection, facts, rows)


# --- what the founder says after that ------------------------------------------------------------------------------

@transaction.atomic
def press(connection, user, *, folder: Optional[str] = None, branch: str = "", address: str = "", note: str = "") -> None:
    """Another go, with what the founder says about their website. Another folder or branch may hold another website, and
    ``note`` says in their own words what isn't right. Each of these begins from the start."""
    if not comes_here(connection):
        raise CantConnect(TAKING_OFF)
    if older.begins_here(connection):
        _bring_over(connection, user)
    if not on_new_path(connection) or connection.state != _CONNECTED:
        raise CantConnect("Connect GitHub first.")
    queue.lock(connection.pk)
    connection.refresh_from_db()
    said, ours = {}, holds_ours(connection)
    if folder is not None:
        said = {"app_folder": _folder(folder), "note": ""}
        connection.app_root = said["app_folder"]
    if note:
        said["note"] = note[:1000]
    if said and ours:
        raise CantConnect("Your articles are on your website already. Disconnect it first, and we take them out cleanly. Then connect it again.")
    if branch and valid_branch(branch) != connection.branch:
        connection.branch = valid_branch(branch)
        if not ours:                            # With our work on it, the branch has another name now.
            said["branch"] = connection.branch
    if address:
        connection.site_url = _public(address)
        setup = WebsiteSetup.objects.select_for_update().only("facts").get(connection=connection)
        setup.facts = {**setup.facts, "address": ""}            # Where it leads is found out again.
        setup.save(update_fields=["facts", "updated_at"])
        for job in queue.unfinished(connection):
            if job.kind == WebsiteJob.CONNECT:
                queue.stop(job, for_now=True)           # It goes on from where it is, and then knows the new one.
    connection.save(update_fields=["app_root", "branch", "site_url", "updated_at"])
    if said:
        start_over(connection, user, **said)
    else:
        _carry_on(connection, user, **({"only": "address"} if address else {}))


def takes_older_button(connection, action: str) -> bool:
    """Whether a button in an app that doesn't know our screens yet is for this app. For a website from before, those are the
    ones that would begin its older setup once more."""
    return on_new_path(connection) or action in _OLDER_SETUP and older.begins_here(connection)


def older_button(connection, user, action: str) -> None:
    """What such a button does."""
    if action not in _TRY_AGAIN:
        raise CantConnect(NEWER)
    press(connection, user)


def _folder(typed: str) -> str:
    try:
        folder = safe_repository_path(typed.strip().strip("/"), allow_empty=True)
    except WebsiteAuthorityError:
        folder = None
    if folder is None or len(folder) > 500:
        raise CantConnect("Write the folder as it is on GitHub, for example apps/web.", 400)
    return folder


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


#: What GitHub says when a founder gives back what they took away.
_RETURNED = frozenset({("installation", "unsuspend"), ("installation", "new_permissions_accepted"), ("installation_repositories", "added")})


def access_returned(event_type: str, payload: Any) -> int:
    """A founder took away our access on GitHub, and gives it back there. What waited for that goes on. Who installs our app
    anew has another installation, and says in MLAI Chat which website it is for."""
    said = payload if isinstance(payload, dict) else {}
    installation = said["installation"].get("id") if isinstance(said.get("installation"), dict) else None
    if not installation or (event_type, said.get("action")) not in _RETURNED:
        return 0                                    # GitHub tells us of everything, and most of it needs no look at anything.
    access.forget(str(installation))
    ours = WebsiteConnection.objects.filter(website_setup__isnull=False, installation_id=str(installation), state=_REVOKED)
    if event_type == "installation_repositories":
        ours = ours.filter(repository_id__in=[each["id"] for each in said.get("repositories_added") or () if isinstance(each, dict) and type(each.get("id")) is int])
    with transaction.atomic():
        there = list(ours.values_list("pk", flat=True))
        WebsiteConnection.objects.filter(pk__in=there).update(state=_CONNECTED, disconnected_at=None, updated_at=timezone.now())
        queue.look_now(WebsiteJob.objects.filter(connection__in=there, problem="reconnect_github"))
    return len(there)
