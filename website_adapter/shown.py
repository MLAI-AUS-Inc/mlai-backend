"""What a founder's screens show about an article and its website: where it stands, one sentence, and what to press.

All of it is worked out from what is on the website and what is on its way. The words and the buttons are part of the
answer, so that the web app, the desktop app and the phone say the same.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from operator import itemgetter
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, TYPE_CHECKING, Tuple
from urllib.parse import urlsplit, urlunsplit

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import queue
from .changes import is_in_their_code
from .models import WebsiteChange, WebsiteJob
from .state import GETTING_READY, LEAVING, NEEDS_YOU, NOT_CONNECTED, READY, WE_ARE_ON_IT
from .words import FOUNDER, GOES_ON, NOT_SHOWN, different, not_seen, said

if TYPE_CHECKING:
    from .publishing import Website

NOT_READY, PUBLISHING, REMOVING, ON_US, LIVE, CHANGED = "not_ready", "publishing", "removing", "on_us", "live", "changed"
#: What a list says beside an article. In every other state it is live in an older version, or it is not published.
_LABELS = {PUBLISHING: "Publishing", REMOVING: "Being taken off", NEEDS_YOU: "Your turn", ON_US: "We are on it", LIVE: "Live",
           CHANGED: "Live, without your last changes"}
#: The button says in a word or two what a worker is doing, so that it never gets wider than it was before the press.
_IN_SHORT = {"Checking it with your newest code": "Checking", "Adding it to a copy of your website": "Checking", "Looking at every page": "Checking",
             "Building a copy of your website": "Checking", "Checking every page": "Checking", "Checking your website without it": "Checking",
             "Fitting it to your newest code": "Fitting it in", "Making a place for your articles": "Fitting it in",
             "Waiting for your other change to go in first": "Waiting", "Waiting for your website to update": "Waiting",
             "Adding it to your website": "Adding it", "Trying it at your host first": "Testing it", "Waiting for your website's own tests": "Testing it",
             "Going live": "Going live",
             "Taking it out again": "Taking it back", "Putting it back": "Putting it back", "Leaving your website as it is": "Stopping"}
_DOING = {WebsiteJob.PUBLISH: (PUBLISHING, "Publishing"), WebsiteJob.REMOVE: (REMOVING, "Taking it off"), WebsiteJob.DISCONNECT: (LEAVING, "Disconnecting")}
#: A button that only says what its state says. Every other one also tells a list how far it is: "Publishing: testing it".
_ITSELF = frozenset(f"{doing}…" for _, doing in _DOING.values())
#: Milliseconds until a screen asks again. It also asks when the founder comes back to it.
SOON, WHILE, LATER = 3_000, 20_000, 60_000
#: Longer than a browser keeps a page. How long that is, its host says. At GitHub Pages it is ten minutes.
_KEPT = timedelta(hours=1)
NOT_YOURS = "Ask the owner of your startup to publish this."
TAKE_OFF, STAY = "remove_article", "stay"
#: While it goes on by itself.
_LEAVE = {PUBLISHING: "You can leave this page. We'll tell you when it's live.", REMOVING: "You can leave this page. We'll tell you when it's done.",
          LEAVING: "You can leave this page. We'll tell you when it's done."}
LONGER = "This takes longer than usual. We keep trying, and you can leave this page."
_BACK = "It is back in your website's code and is going live again."
_BEHIND = "Something else on your website is being finished first. This one follows by itself."
_EARLIER = "The version from before your last change is going live now. Publish again for this one."
_WITH_PAGE = "This also puts your articles page on your website."
_OLDER_LIVE = "Your website still shows it without your last changes."
_OLDER_WAITS = "It is in your website's code without your last changes, and visitors don't see it yet."
_NOT_YET = "Not live yet"
#: Why something isn't there as it was published last, when nobody planned that in the app.
ENDED = {"layout_changed": "Your article's layout changed after you pressed Publish. Review the article before publishing again.",
         "look_again": "Your articles page changed after you pressed Publish. Look at it once more, then publish again.",
         "closed_on_github": "This was closed on GitHub, so nothing changed on your website. Publish again when you want it there.",
         "taken_out": "What you published was taken out of your website's code. Publish again when you want it there."}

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
    waits: bool = False                     # An older version is in their code, and visitors never found any.


def article(website: "Website", article_id: str, version: str, *, not_ready: str, may: bool) -> Dict[str, Any]:
    name, live = queue.of_article(article_id, version), website.newest(article_id)
    from .directory_jobs import protected, visible as verified
    visible = live and verified(website, live)
    thing = _Thing(name, live, website.is_live(name), view("View article", website.to_open(live)) if visible else None,
                   button("See that page", "articles_page") if website.brings_page else None, not_ready, waits(website, article_id))
    live_version = live.article_version if visible and not website.left else ""
    sent = _as_sent(thing, _of(website, thing), may)
    if protected(website.record):
        if sent["state"] == CHANGED and live_version and live_version != version:
            sent["label"] = "Earlier version live · Latest edits private"
        elif sent["state"] == NEEDS_YOU and any(name in job.about and job.problem == "needs_review_on_github" for job in website.publishing()):
            sent["label"] = "Waiting for approval"
        elif sent["state"] == PUBLISHING and (sent["button"] or {}).get("does") == "articles_page":
            sent["label"] = "Checking the public page"
        elif not live_version and sent["label"] == _LABELS[CHANGED]:
            sent["label"] = "Awaiting public check"
    return {"version": version, "liveVersion": live_version, **sent}


def articles_page(website: "Website", *, may: bool) -> Optional[Dict[str, Any]]:
    """The page that lists all articles. None before we know the website. One they always had is live from the start. The last
    article takes it along, and until no visitor finds it any more it is being taken off like that one."""
    row = website.setup or next((row for row in reversed(website.on) if row.kind == WebsiteChange.SETUP), None)
    if row is None:
        return None
    from .directory_jobs import protected, verified_here
    if protected(website.record) and not website.brings_page and not verified_here(website.record, website.connection):
        return {"id": str(row.pk), "state": READY, "label": "Awaiting public check", "words": "Check this page under Website.",
                "button": button("Review website", "articles_page"), "other": None}
    if not protected(website.record) and website.brings_page and website.lists_its_own:           # Nothing to publish or to take off. What we add goes in with an article.
        return {"id": str(row.pk), "state": LIVE, "label": _LABELS[LIVE], "words": "", "button": view("View your articles page", website.to_open(row)), "other": None}
    live = None if website.brings_page else row
    thing = _Thing(queue.of_setup(row.pk), live, live is not None, live and view("View your articles page", website.to_open(live)))
    goes = website.page_goes if live is None else None
    return {"id": str(row.pk), **_as_sent(thing, on_its_way(website, goes) if goes else _of(website, thing), may)}


def waits(website: "Website", article_id: str) -> bool:
    """Whether an article is in their code and still on its way to visitors, who never found it in any version."""
    asked = any(article_id in map(queue.id_in, job.about) for job in website.publishing())
    return asked and website.newest(article_id) is not None and not _found(website, article_id)


def _found(website: "Website", article_id: str) -> bool:
    return any(_was_there(row) for row in website.on if row.article_id == article_id)


def ask_again_in(website: "Website", things: Iterable[Optional[Mapping[str, Any]]]) -> int:
    """How long a screen that shows ``things`` can wait before it asks how they are."""
    states = {website.standing["state"], *(thing["state"] for thing in things if thing)}
    if states & {PUBLISHING, REMOVING}:
        return SOON
    return WHILE if states & {GETTING_READY, LEAVING, NEEDS_YOU, WE_ARE_ON_IT, ON_US} else LATER


def _as_sent(thing: _Thing, shown: _Shown, may: bool) -> Dict[str, Any]:
    state, words, first, other = shown
    if not may:
        if first and first["does"] == "publish":
            words, first = NOT_YOURS, button("Publish", "")
        first, other = (None if each and each["does"] in ("publish", TAKE_OFF, STAY) else each for each in (first, other))
    older = _NOT_YET if thing.waits else _LABELS[CHANGED] if thing.live else "Not published"
    label = older if state == CHANGED else _LABELS.get(state, older)
    if state in (PUBLISHING, REMOVING) and first and first["text"] not in _ITSELF:
        label = f"{label}: {first['text'][:1].lower()}{first['text'][1:].rstrip('…')}"
    return {"state": state, "label": label, "words": words, "button": first, "other": other}


def _of(website: "Website", thing: _Thing) -> _Shown:
    same_article: List[WebsiteJob] = [job for job in reversed(website.jobs) if queue.id_in(thing.name) in map(queue.id_in, job.about)]
    if removal := next((job for job in same_article if job.kind == WebsiteJob.REMOVE and not queue.is_ending(job)), None):
        return on_its_way(website, removal, name=thing.name, view=thing.view)
    publishing = [job for job in website.publishing() if job in same_article]
    page = queue.id_in(thing.name) == "setup"           # There is only one. When a worker has to mend it on its way, it gets another name.
    if job := next((job for job in publishing if thing.name in job.about or page and not job.problem), None):
        return on_its_way(website, job, name=thing.name, view=thing.view)
    if thing.live:
        from .directory_jobs import visible
        if not visible(website, thing.live):
            return PUBLISHING, "The change is in your website's code. Its public pages still need checking.", button("Check website", "articles_page"), None
    if thing.is_live:
        return LIVE, "" if _was_there(thing.live) else f"It is in your website's code. {not_seen(website.facts)}", thing.view, None
    older = None if thing.waits else thing.view         # Nobody finds a page there yet.
    if thing.not_ready:
        return NOT_READY, thing.not_ready, button("Publish", ""), older
    if website.standing["state"] != READY:
        return *website_first(website), older
    if any(not job.problem for job in publishing):
        words = _EARLIER
    else:
        ended = {} if publishing else website.not_there.get(queue.id_in(thing.name), {})
        words = next((words for how, words in ENDED.items() if how in ended), _older(website, thing) if thing.live else _WITH_PAGE if thing.page and not website.lists_its_own else "")
    other = older or (thing.page if words in (_WITH_PAGE, ENDED["look_again"]) else None)
    return CHANGED if thing.live else READY, words, button("Publish changes" if thing.live else "Publish", "publish"), other


def _older(website: "Website", thing: _Thing) -> str:
    """What visitors have of an article that is newer here than in their code."""
    if thing.waits:
        return _OLDER_WAITS
    return _OLDER_LIVE if _found(website, thing.live.article_id) else f"It is in your website's code without your last changes. {not_seen(website.facts)}"


def website_first(website: "Website") -> Tuple[str, str, Button]:
    """Nothing can be published before the website is ready for it."""
    state, words, action = (website.standing[name] for name in ("state", "words", "action"))
    if website.begins_here:
        return state, "Get your website ready first. It is one press, and nothing on it changes before you publish.", button("Get it ready", "try_again")
    if state == NOT_CONNECTED and not action:
        return state, "Connect your website, and publish it there in one press.", button("Connect your website", "connect")
    if state == GETTING_READY:
        words = "We are getting your website ready. You can publish as soon as that is done."
    elif state == LEAVING:
        words = "Your website is being disconnected."
    return ON_US if state == WE_ARE_ON_IT else state, words, leads(action) if action else button("Publish", "")


def on_its_way(website: "Website", job: WebsiteJob, *, name: str = "", view: Button = None) -> _Shown:
    """How far a job is that puts something on their website or takes it off. ``name`` is what it is about, and ``view``
    opens what is there now."""
    state, doing = _DOING[job.kind]
    working_on_it = busy(_IN_SHORT.get(job.step, doing), job.step)
    if job.problem:
        return _stopped(website, job, view)
    if job.state == WebsiteJob.QUEUED and job.attempts > 1:
        return state, LONGER, working_on_it, None
    if job.state == WebsiteJob.QUEUED and not job.step:
        working = next((other for other in website.jobs if other.state == WebsiteJob.WORKING), None)
        if working and name in working.about:         # It is being checked. That counts.
            return state, _LEAVE[state], busy("Checking", working.step), None
        first = [other for other in website.jobs if other.kind in (WebsiteJob.PUBLISH, WebsiteJob.REMOVE) and other.created_at < job.created_at
                 and queue.THERE_AGAIN not in other.about]
        if working or any(not other.problem for other in first):
            return state, _BEHIND, busy("Waiting"), None
        return state, _LEAVE[state], busy("Starting"), None
    return state, _BACK if queue.THERE_AGAIN in job.about else _LEAVE[state], working_on_it, None


def _stopped(website: "Website", job: WebsiteJob, view: Button) -> _Shown:
    off = job.kind != WebsiteJob.PUBLISH
    found, again = said(job.problem, host=website.host, link=job.link, off=off), button("Try again", TAKE_OFF if off else "publish")
    if job.problem in NOT_SHOWN and not off:
        found["words"] = f"{found['words']} {looks_different(website.facts, website.rows, inside=True)}".strip()
    if job.state == WebsiteJob.NEEDS_US or job.problem not in FOUNDER:
        return ON_US, found["words"], again if job.problem == "our_machine" else None, view
    keep = button("Keep it on your website", STAY) if off and not is_out(job) else None
    if found["action"] is None:
        return NEEDS_YOU, found["words"], again, keep
    # A host that took none of it looks again only at something new. For the rest we see by ourselves when it is done.
    seen = job.problem in queue.SEEN_AT_ONCE - {"host_refused", "host_is_full"}
    return ON_US if job.problem in GOES_ON else NEEDS_YOU, found["words"], leads(found["action"]), keep if seen else again


def looks_different(facts: Mapping[str, Any], rows: Sequence[WebsiteChange], *, inside: bool = False) -> str:
    """What else to say when visitors saw another website than this code makes. It stands beside "ready" while the code is still as we
    found it, and ``inside`` where something of ours is in it and doesn't show. Once visitors saw something of ours, it is the right code.
    A removal tells nothing: they don't find the article on any other website either."""
    if not facts.get("live_differs") or any(row.landed.get("seen_live_at") for row in rows if row.kind != WebsiteChange.REMOVAL) or is_in_their_code(rows) and not inside:
        return ""
    return different(facts, inside=inside)


def is_out(job: WebsiteJob) -> bool:
    """What a job takes off is out of their code already. It only waits for the live page."""
    return bool(job.result.get("merged"))


def button(text: str, does: str, *, link: str = "", busy: bool = False, step: str = "") -> Dict[str, Any]:
    """``does``: publish, link, or what to open the website screen for: connect, reconnect_github, choose_website, address or
    articles_page. For what is being taken off also ``TAKE_OFF``, to try that again, and ``STAY``, to leave it on after all:
    those are presses of ``leaving.py``. Empty when it can't be pressed.
    ``step``: what is happening right now in full, for who can't see a button or rests on it."""
    return {"text": text, "does": does, "link": link, "busy": busy, "step": step}


def leads(action: Mapping[str, str]) -> Dict[str, Any]:
    return button(action["text"], action["does"], link=action["link"])


def busy(text: str, step: str = "") -> Dict[str, Any]:
    return button(f"{text}…", "", busy=True, step=step)


def to_open(address: str, row: WebsiteChange, rows: Iterable[WebsiteChange]) -> str:
    """Where a button leads that opens the page of ``row``. Whoever looked at it before its last change may still have the older one in
    their browser, and would think that nothing happened. So for an hour the address says when it changed, and under that one no browser
    has anything yet. What visitors have for the first time keeps its plain address, because founders copy that and send it round."""
    lists_all = row.kind == WebsiteChange.SETUP                 # The articles page changes with every article.
    about = [each for each in rows if lists_all or each.article_id == row.article_id]
    when, last = max(((when, each) for each in about if (when := _seen(each))), key=itemgetter(0), default=(None, None))
    if not address or when is None or when < timezone.now() - _KEPT:
        return address
    others = [each for each in about if each.landed.get("pull_request") != last.landed.get("pull_request")]
    if not any(map(_was_there, others)):
        return address
    parts, mark = urlsplit(address), f"updated={when:%H%M%S}"
    return urlunsplit(parts._replace(query=f"{parts.query}&{mark}" if parts.query else mark))


def _was_there(row: WebsiteChange) -> bool:
    """A visitor found it, or it was on their website before we came."""
    return bool(row.landed.get("seen_live_at") or row.imported or not row.made.get("files"))


def _seen(row: WebsiteChange) -> Optional[datetime]:
    """When a visitor found it, or found it gone."""
    when = parse_datetime(str(row.landed.get("seen_live_at") or ""))
    return when if when and timezone.is_aware(when) else None


def view(text: str, link: str) -> Button:
    return button(text, "link", link=link) if link else None
