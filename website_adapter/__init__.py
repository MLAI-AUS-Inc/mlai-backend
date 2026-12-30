"""A founder's website as MLAI works with it: what we know about it, every change we made in it, and the work.

Content Factory does the work and asks for it (``queue.py``). This app holds the truth. Other apps use the functions in
this file and nothing else of it. The agreement behind it is content-factory's ``docs/decisions.md``, 2026-12-23.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping


# --- which websites are ours ---------------------------------------------------------------------------------------

def on_new_path(connection) -> bool:
    """Whether a website began here. One from before this app begins with its owner's next press (``older.begins_here``)."""
    from content_factory.website_models import WebsiteConnection

    from .models import WebsiteSetup

    if not isinstance(connection, WebsiteConnection) or connection._state.adding:       # Not in the database yet.
        return False
    return WebsiteSetup.objects.filter(connection=connection).exists()


def is_leaving(connection) -> bool:
    """Whether the founder is disconnecting a website. Nothing new goes on it from the press on."""
    from content_factory.website_models import WebsiteConnection

    from .models import WebsiteJob
    from .queue import ENDED

    if not isinstance(connection, WebsiteConnection) or connection._state.adding:
        return False
    return WebsiteJob.objects.filter(connection=connection, kind=WebsiteJob.DISCONNECT).exclude(state__in=ENDED).exists()


# --- what others ask and tell --------------------------------------------------------------------------------------

def state_of(connection) -> Dict[str, Any]:
    """Where a website stands: ``{"state", "words", "action"}``. Worked out from the facts each time, never stored."""
    from .state import state_of as work_out

    return work_out(connection)


def is_ready(connection) -> bool:
    """Whether a website is one of ours, and ready for articles."""
    from .state import READY

    return on_new_path(connection) and state_of(connection)["state"] == READY


def before_writing(config):
    """What has to happen at a startup's website before an article is written for it: ``{"words", "button"}``, or None."""
    from .shown_home import before_writing as work_out

    return work_out(config)


def takes_no_articles(since, organization=None):
    """The websites that turned out to take no articles since then: ``(organization_id, began, ended)`` of getting each ready.
    ``organization``: only the ones of this one.

    One that is given another try, or another address, is no longer among them. When that ends the same way it is, with the
    times of its first try: from then on its founder knew."""
    from .models import WebsiteJob
    from .queue import ENDED
    from .state import CANNOT, standing
    from .words import NOBODY

    in_vain = WebsiteJob.objects.filter(kind=WebsiteJob.CONNECT, problem__in=NOBODY, state__in=ENDED).defer("saved", "request")
    recent = in_vain.filter(ended_at__gte=since).select_related("connection")
    if organization is not None:
        recent = recent.filter(connection__organization=organization)
    for job in recent:
        now, about = standing(job.connection)
        if now["state"] == CANNOT and about is not None and about.pk == job.pk:
            first = in_vain.filter(connection__organization_id=job.connection.organization_id).order_by("created_at").first()
            yield job.connection.organization_id, first.created_at, first.ended_at


def heard_from_github(event_type: str, payload: Any) -> None:
    """GitHub says that something happened in a repository, or with our access to it. It may be what a founder had to do, or
    what they undid."""
    from . import granted, put_back, queue

    granted.heard_from_github(event_type, payload)
    put_back.heard_from_github(event_type, payload)
    queue.heard_from_github(payload)


def owner_left(organization, user) -> None:
    """Somebody leaves a startup that goes on without them. We don't open what only they had let us open any more."""
    from .granted import owner_left as leave

    leave(organization, user)


def startup_deleted(organization) -> None:
    """The startup was deleted here. All that we know about its website goes with it. The website itself stays as it is."""
    from .ending import erase

    erase(organization)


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
