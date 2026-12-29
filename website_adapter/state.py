"""Where a website stands, worked out from the facts each time somebody asks. It is never stored, so it can't be wrong."""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from content_factory.website_models import WebsiteConnection

from .models import WebsiteJob, WebsiteSetup
from .queue import ENDED, WHOLE_WEBSITE, unfinished
from .words import FOUNDER, GOES_ON, NOBODY, said

NOT_CONNECTED, GETTING_READY, READY, NEEDS_YOU, WE_ARE_ON_IT, CANNOT, LEAVING = STATES = (
    "not_connected", "getting_ready", "ready", "needs_you", "we_are_on_it", "cannot", "leaving")
_AT_WORK = (WebsiteJob.QUEUED, WebsiteJob.WORKING)


def state_of(connection) -> Dict[str, Any]:
    """``{"state", "words", "action"}``. ``words`` is one sentence for the founder, or what is happening now. ``action``
    is the one thing to press, or None."""
    return standing(connection)[0]


def standing(connection) -> Tuple[Dict[str, Any], Optional[WebsiteJob]]:
    """The same, and the job that it is about."""
    if connection is None or connection.state == WebsiteConnection.State.DISCONNECTED:
        return _is(NOT_CONNECTED), None
    setup = WebsiteSetup.objects.filter(connection=connection).defer("look").first()
    host = str(setup.facts.get("host") or "") if setup else ""
    if setup and connection.state == WebsiteConnection.State.REVOKED:
        return _is(NOT_CONNECTED, **said("reconnect_github")), None
    jobs = unfinished(connection)
    leaving = next((job for job in jobs if job.kind == WebsiteJob.DISCONNECT), None)
    if leaving:
        return _of(leaving, host, at_work=LEAVING), leaving
    if setup is None:                   # From before this app, and its owner hasn't pressed yet.
        return _is(NOT_CONNECTED), None
    if held_up := next((job for job in jobs if job.problem in WHOLE_WEBSITE), None):
        return _of(held_up, host, at_work=READY), held_up
    if setup.method_version:
        from .destination import blocker

        if words := blocker(connection, setup):
            return _is(NEEDS_YOU, words=words, action={"text": "Check your website", "does": "choose_website", "link": ""}), None
        return _is(READY), None
    connecting = last_connect(connection)
    if connecting and connecting.state == WebsiteJob.DONE and connecting.result.get("directory"):
        # A private directory choice can remain open while the founder drafts.
        return _is(READY), None
    return (_of(connecting, host, at_work=GETTING_READY) if connecting else _is(NOT_CONNECTED)), connecting


def last_connect(connection) -> Optional[WebsiteJob]:
    jobs = WebsiteJob.objects.filter(connection=connection, kind=WebsiteJob.CONNECT)
    return jobs.defer("saved", "request").order_by("-created_at").first()


def _of(job: WebsiteJob, host: str, *, at_work: str) -> Dict[str, Any]:
    """What one job makes of it. While a job only looks again whether something was done, it still waits for that."""
    if job.problem in NOBODY:
        return _is(CANNOT, **said(job.problem, host=host))
    if job.problem and job.state not in ENDED:
        ours = job.state == WebsiteJob.NEEDS_US or job.problem not in FOUNDER - GOES_ON
        return _is(WE_ARE_ON_IT if ours else NEEDS_YOU, **said(job.problem, host=host, link=job.link, off=job.kind == WebsiteJob.DISCONNECT))
    if job.state in _AT_WORK:
        return _is(at_work, words=job.step)
    return _is(NOT_CONNECTED)


def _is(state: str, *, words: str = "", action: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    return {"state": state, "words": words, "action": action}
