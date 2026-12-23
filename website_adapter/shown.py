"""What a founder's screens show about publishing an article: where it stands, one sentence, and what to press.

All of it is worked out from what is on the website and what is on its way. The words and the buttons are part of the
answer, so that the web app, the desktop app and the phone say the same.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, TYPE_CHECKING, Tuple

from . import queue
from .models import WebsiteChange, WebsiteJob
from .state import GETTING_READY, LEAVING, NEEDS_YOU, NOT_CONNECTED, READY, WE_ARE_ON_IT
from .words import FOUNDER, said

if TYPE_CHECKING:
    from .publishing import Website

NOT_READY, PUBLISHING, REMOVING, ON_US, LIVE, CHANGED = "not_ready", "publishing", "removing", "on_us", "live", "changed"
#: What a list says beside an article. In every other state it is live in an older version, or it is not published.
_LABELS = {PUBLISHING: "Publishing", REMOVING: "Being taken off", NEEDS_YOU: "Your turn", ON_US: "We are on it", LIVE: "Live",
           CHANGED: "Live, without your last changes"}
#: The button says in a word or two what a worker is doing, so that it never gets wider than it was before the press.
_IN_SHORT = {"Checking it with your newest code": "Checking", "Adding it to a copy of your website": "Checking", "Looking at every page": "Checking",
             "Building a copy of your website": "Checking", "Checking every page": "Checking", "Fitting it to your newest code": "Fitting it in",
             "Making a place for your articles": "Fitting it in", "Waiting for your other change to go in first": "Waiting",
             "Adding it to your website": "Adding it", "Trying it at your host first": "Testing it", "Going live": "Going live",
             "Taking it out again": "Taking it back"}
#: Milliseconds until a screen asks again. It also asks when the founder comes back to it.
_SOON, _WHILE, _LATER = 3_000, 20_000, 60_000
NOT_YOURS = "Ask the owner of your startup to publish this."
_LEAVE = "You can leave this page. We'll tell you when it's live."
_LONGER = "This takes longer than usual. We keep trying, and you can leave this page."
_BEHIND = "Something else on your website is being finished first. This one follows by itself."
_EARLIER = "The version from before your last change is going live now. Publish again for this one."
_WITH_PAGE = "This also puts your articles page on your website."
_OLDER_LIVE = "Your website still shows it without your last changes."
_NOT_OPENED = "It is in your website's code. We couldn't open your website to look at it."
#: Why a publish ended without getting there, when nobody planned that in the app.
ENDED = {"look_again": "Your articles page changed after you pressed Publish. Look at it once more, then publish again.",
         "closed_on_github": "This was closed on GitHub, so nothing changed on your website. Publish again when you want it there."}

Button = Optional[Dict[str, Any]]
_Shown = Tuple[str, str, Button, Button]        # The state, one sentence, what to press, and what else to press.


class _Thing(NamedTuple):
    """An article in the version the founder sees, or the articles page."""

    name: str                               # What a job is about when it brings this.
    live: Optional[WebsiteChange]           # How it is on the website now, in whatever version.
    is_live: bool                           # In this version.
    view: Button                            # Opens it there.
    page: Button = None                     # Shows the articles page that comes along.
    not_ready: str = ""                     # Why it can't be published yet.


def article(website: "Website", article_id: str, version: str, *, not_ready: str, may: bool) -> Dict[str, Any]:
    name, live = queue.of_article(article_id, version), website.newest(article_id)
    thing = _Thing(name, live, website.is_live(name), live and _view("View article", website.address(live)),
                   _button("See that page", "articles_page") if website.brings_page else None, not_ready)
    return {"version": version, "liveVersion": live.article_version if live else "", **_as_sent(thing, _of(website, thing), may)}


def articles_page(website: "Website", *, may: bool) -> Optional[Dict[str, Any]]:
    """The page that lists all articles. None before we know the website. One they always had is live from the start."""
    row = website.setup or next((row for row in reversed(website.on) if row.kind == WebsiteChange.SETUP), None)
    if row is None:
        return None
    live = None if website.brings_page else row
    thing = _Thing(queue.of_setup(row.pk), live, live is not None, live and _view("View your articles page", website.address(live)))
    return {"id": str(row.pk), **_as_sent(thing, _of(website, thing), may)}


def ask_again_in(website: "Website", things: Iterable[Optional[Mapping[str, Any]]]) -> int:
    """How long a screen that shows ``things`` can wait before it asks how they are."""
    states = {website.standing["state"], *(thing["state"] for thing in things if thing)}
    if states & {PUBLISHING, REMOVING}:
        return _SOON
    return _WHILE if states & {GETTING_READY, LEAVING, NEEDS_YOU, WE_ARE_ON_IT, ON_US} else _LATER


def _as_sent(thing: _Thing, shown: _Shown, may: bool) -> Dict[str, Any]:
    state, words, button, other = shown
    if not may:
        if button and button["does"] == "publish":
            words, button = NOT_YOURS, _button("Publish", "")
        other = None if other and other["does"] == "publish" else other
    label = _LABELS.get(state, _LABELS[CHANGED] if thing.live else "Not published")
    return {"state": state, "label": label, "words": words, "button": button, "other": other}


def _of(website: "Website", thing: _Thing) -> _Shown:
    same_article: List[WebsiteJob] = [job for job in reversed(website.jobs) if queue.id_in(thing.name) in map(queue.id_in, job.about)]
    if removal := next((job for job in same_article if job.kind == WebsiteJob.REMOVE), None):
        return REMOVING, "", _busy("Taking it off", removal.step), None
    publishing = [job for job in website.publishing() if job in same_article]
    if job := next((job for job in publishing if thing.name in job.about), None):
        return _on_its_way(website, thing, job)
    if thing.is_live:
        opened = thing.live.landed.get("seen_live_at") or thing.live.imported or not thing.live.made.get("files")
        return LIVE, "" if opened else _NOT_OPENED, thing.view, None
    if thing.not_ready:
        return NOT_READY, thing.not_ready, _button("Publish", ""), thing.view
    if website.standing["state"] != READY:
        return *website_first(website), thing.view
    if any(not job.problem for job in publishing):
        words = _EARLIER
    else:
        ended = website.cancelled.get(queue.id_in(thing.name), {})
        words = next((words for how, words in ENDED.items() if how in ended), _OLDER_LIVE if thing.live else _WITH_PAGE if thing.page else "")
    other = thing.view or (thing.page if words in (_WITH_PAGE, ENDED["look_again"]) else None)
    return CHANGED if thing.live else READY, words, _button("Publish changes" if thing.live else "Publish", "publish"), other


def website_first(website: "Website") -> Tuple[str, str, Button]:
    """Nothing can be published before the website is ready for it."""
    state, words, action = (website.standing[name] for name in ("state", "words", "action"))
    if state == NOT_CONNECTED and not action:
        return state, "Connect your website, and publish it there in one press.", _button("Connect your website", "connect")
    if state == GETTING_READY:
        words = "We are getting your website ready. You can publish as soon as that is done."
    elif state == LEAVING:
        words = "Your website is being disconnected."
    return ON_US if state == WE_ARE_ON_IT else state, words, _leads(action) if action else _button("Publish", "")


def _on_its_way(website: "Website", thing: _Thing, job: WebsiteJob) -> _Shown:
    if job.problem:
        return _stopped(website, thing, job)
    if job.state == WebsiteJob.QUEUED and job.attempts > 1:
        return PUBLISHING, _LONGER, _publishing(job.step), None
    if job.state == WebsiteJob.QUEUED and not job.step:
        working = next((other for other in website.jobs if other.state == WebsiteJob.WORKING), None)
        if working and thing.name in working.about:         # It is being checked. That counts.
            return PUBLISHING, _LEAVE, _busy("Checking", working.step), None
        first = [other for other in website.jobs if other.kind in (WebsiteJob.PUBLISH, WebsiteJob.REMOVE) and other.created_at < job.created_at]
        if working or any(not other.problem for other in first):
            return PUBLISHING, _BEHIND, _busy("Waiting"), None
        return PUBLISHING, _LEAVE, _busy("Starting"), None
    return PUBLISHING, _LEAVE, _publishing(job.step), None


def _stopped(website: "Website", thing: _Thing, job: WebsiteJob) -> _Shown:
    found, again = said(job.problem, host=website.host, link=job.link), _button("Try again", "publish")
    if job.state == WebsiteJob.NEEDS_US or job.problem not in FOUNDER:
        return ON_US, found["words"], again if job.problem == "our_machine" else None, thing.view
    if found["action"] is None:
        return NEEDS_YOU, found["words"], again, None
    # A host that refused looks again only at something new. For the rest we see by ourselves when it is done.
    by_itself = job.problem in queue.SEEN_AT_ONCE and job.problem != "host_refused"
    return NEEDS_YOU, found["words"], _leads(found["action"]), None if by_itself else again


def _button(text: str, does: str, *, link: str = "", busy: bool = False, step: str = "") -> Dict[str, Any]:
    """``does``: publish, link, or what to open the website screen for: connect, reconnect_github, choose_website, address or
    articles_page. Empty when it can't be pressed.
    ``step``: what is happening right now in full, for who can't see a button or rests on it."""
    return {"text": text, "does": does, "link": link, "busy": busy, "step": step}


def _leads(action: Mapping[str, str]) -> Dict[str, Any]:
    return _button(action["text"], action["does"], link=action["link"])


def _publishing(step: str) -> Dict[str, Any]:
    return _busy(_IN_SHORT.get(step, "Publishing"), step)


def _busy(text: str, step: str = "") -> Dict[str, Any]:
    return _button(f"{text}…", "", busy=True, step=step)


def _view(text: str, link: str) -> Button:
    return _button(text, "link", link=link) if link else None
