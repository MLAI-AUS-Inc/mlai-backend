"""A founder's website as MLAI works with it: what we know about it, every change we made in it, and the work.

Content Factory does the work and asks for it (``queue.py``). This app holds the truth. Other apps use the functions in
this file and nothing else of it. The agreement behind it is content-factory's ``docs/decisions.md``, 2026-12-23.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping


# --- which websites are ours ---------------------------------------------------------------------------------------

def on_new_path(connection) -> bool:
    """Whether this app looks after a website. Older code asks this first, and leaves the website alone when it does."""
    from content_factory.website_models import WebsiteConnection

    from .models import WebsiteSetup

    if not isinstance(connection, WebsiteConnection) or connection._state.adding:       # Not in the database yet.
        return False
    return WebsiteSetup.objects.filter(connection=connection).exists()


def comes_here(connection) -> bool:
    """Whether what a founder does about their website is for this app. ``connection`` is the one their startup has, or None.
    It is, whoever they are, and a website from before this app begins here with their next press. Only while the older code
    takes articles off it, that goes to its end there."""
    from content_factory.website_lifecycle import removal_in_progress
    from content_factory.website_models import WebsiteConnection

    if connection is None:
        return True
    if not isinstance(connection, WebsiteConnection) or connection._state.adding:       # Not in the database yet.
        return False
    return on_new_path(connection) or not removal_in_progress(connection)


def is_leaving(connection) -> bool:
    """Whether the founder is disconnecting a website, whoever looks after it. Nothing new goes on it from the press on."""
    from content_factory.website_models import WebsiteConnection

    from .models import WebsiteJob
    from .queue import ENDED

    if not isinstance(connection, WebsiteConnection) or connection._state.adding:
        return False
    return WebsiteJob.objects.filter(connection=connection, kind=WebsiteJob.DISCONNECT).exclude(state__in=ENDED).exists()


def leave_alone(connection) -> None:
    """Older code calls this before it changes anything. It ends there when this app looks after the website."""
    if on_new_path(connection):
        from .connecting import NEWER, CantConnect

        raise CantConnect(NEWER)


# --- what others ask and tell --------------------------------------------------------------------------------------

def state_of(connection) -> Dict[str, Any]:
    """Where a website stands: ``{"state", "words", "action"}``. Worked out from the facts each time, never stored."""
    from .state import state_of as work_out

    return work_out(connection)


def is_ready(connection) -> bool:
    """Whether a website is one of ours, and ready for articles."""
    from .state import READY

    return on_new_path(connection) and state_of(connection)["state"] == READY


def heard_from_github(event_type: str, payload: Any) -> None:
    """GitHub says that something happened in a repository, or with our access to it. It may be what a founder had to do, or
    what they undid."""
    from . import connecting, put_back, queue

    connecting.access_returned(event_type, payload)
    put_back.heard_from_github(event_type, payload)
    queue.heard_from_github(payload)


def start_check(connection, package: Mapping[str, Any], user=None):
    """Try a finished article on a copy of the website, before anybody presses Publish. ``package`` is the article as it goes
    to the website. The job, or None when there is nothing to try."""
    from .trying import start

    return start(connection, package, user)


def check_for(connection, article_id: str, version: str):
    """How far that is for one version of an article, and what the newest try of it showed: its page and the articles page as
    they were built, and pictures of them. ``trying.seen`` names each field."""
    from .trying import seen

    return seen(connection, article_id, version)


def renew_look(connection) -> bool:
    """Somebody reads an article, or will soon. When the founder has another design now, ``WebsiteSetup.look`` gets it a
    little later. True for as long as nobody knows yet."""
    from .trying import renew_look as ask

    return ask(connection)
