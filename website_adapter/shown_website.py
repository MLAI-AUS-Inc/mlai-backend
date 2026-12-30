"""What a founder's screens show about their website: where it stands, what we found, and what to press.

Like for articles in ``shown.py``, the words and the buttons are part of the answer, so that the web app, the desktop app
and the phone say the same. The home of their startup says it in short (``shown_home.py``).
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

from django.apps import apps
from django.utils import timezone

from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from integrations.services import github_callback_reasons as github, github_owner_requests
from integrations.services.github_installations import user_github_installations

from . import authority, files, queue, trips
from .connecting import Taken, holds_ours
from .models import WebsiteChange, WebsiteJob
from .publishing import Website
from .shown import Button, busy, button, leads, looks_different, on_its_way
from .state import CANNOT, GETTING_READY, LEAVING, NEEDS_YOU, NOT_CONNECTED, READY, WE_ARE_ON_IT, last_connect
from .trying import place_of
from .words import BESIDE, CHOOSE, HOSTS, RECONNECT, WITH_THE_FIRST

_TITLES = {NOT_CONNECTED: "Connect your website", GETTING_READY: "We are getting your website ready", READY: "Your website is ready for articles",
           NEEDS_YOU: "Your website needs you", WE_ARE_ON_IT: "We are on it", CANNOT: "We can't add articles to this website",
           LEAVING: "Your website is being disconnected"}
CONNECT = "Connect GitHub, and we get your website ready for articles. Nothing on it changes before you publish."
OWNER = "An owner of your GitHub organisation has to approve this first. Return to Website to check access after approval."
WHICH = "Where is your website's code on GitHub? If you're unsure, ask the person who manages your website. We'll prepare a private preview."
_IN_LINE = "We are getting other websites ready right now, and begin with yours in about {minutes} minutes."
_TOMORROW = "We got as many websites ready today as we can in one day, and begin with yours in about {hours}."
_WORKING = "We find the right place for your articles and try it on a copy of your website. Most websites take up to half an hour, a large one up to an hour and a half."
_LONGER = "This takes longer than usual. We keep trying."
_LEAVE = "You can leave this page. Return to Website to check progress."
#: The same on the home of their startup, without the title and the buttons of this page.
_WORKING_IN_SHORT = "We are getting your website ready. Most take up to half an hour, a large one up to an hour and a half."
_LONGER_IN_SHORT = "Getting your website ready takes longer than usual. We keep trying."
_LONG = timedelta(minutes=20)           # In the queue, before we say so.
#: In milliseconds, how soon a screen asks again: while we work, while something may have changed, and otherwise.
_SOON, _LATER, _SELDOM = 4_000, 15_000, 60_000
_LIVE, _IN_CODE = "Your articles page is on your website.", "Your articles page is in your website's code."       # Until a visitor finds it.
#: Their website is built without their keys, so a home page may say "Map disabled" in its picture.
_SAMPLES = ("The pictures show sample articles of ours, which never go online. A map or a login can look different in them, because "
            "your keys stay with you.")
_NOT_OPENED = "We couldn't open your website at {address}, so we went by its code alone."
_NO_ADDRESS = "We don't know the address of your website yet, so we went by its code alone."
_SEVERAL = "We found more than one website. Choose where you'd like your articles to appear."
_CHOOSE_AGAIN = "Choose the website you'd like to use."
_NOT_YOURS = "Ask the owner of your startup to do this."
_TRY_AGAIN, _REPOSITORY, _GITHUB = button("Try again", "try_again"), button("Choose your website", "choose_repository"), button("Connect GitHub", "connect")
#: Signing in on GitHub is enough where MLAI is installed already. GitHub's page for that sends nobody back to us.
_CHECK, _GIVE = button("Check access", "sign_in"), button("Give access", "connect")
_ON_GITHUB = "Finish connecting on GitHub. If MLAI is installed already, choose Check access."


class _Shown(NamedTuple):
    words: str
    button: Button = None
    other: Button = None
    title: str = ""                     # When it isn't the one of the state.
    page: str = ""                      # What comes after the words for somebody who has this page open.
    in_short: str = ""                  # Instead of the words on the home of their startup, where this title and these buttons aren't.


def read(organization, user, *, may: bool, company_id="", website=None) -> Dict[str, Any]:
    """``newPath`` tells an app with older screens that these are the ones. ``may`` is whether this person may change anything
    about it, and ``canStartOver`` whether another repository, another folder or a wish is still possible."""
    website = website or Website(organization, older=True)
    connection, job = website.connection, website.job
    if connection:
        queue.founder_is_back(connection)
    state, shown = says(website, organization, user)
    if not may:
        first, other = (each if each and (each["busy"] or each["does"] == "articles") else None for each in (shown.button, shown.other))
        shown = shown._replace(words=_NOT_YOURS if state in (NOT_CONNECTED, NEEDS_YOU, CANNOT) else shown.words, button=first, other=other)
    there = connection is not None and connection.state != WebsiteConnection.State.DISCONNECTED
    private = may or not authority.protected(connection)
    if not private:
        shown = shown._replace(page="", words=_NOT_YOURS if state != READY else "Your website is connected.")
    from .directory_jobs import protected
    guarded = protected(website.record)
    found = _found(website, user, company_id) if private and state == READY and not guarded else None
    if guarded and state == READY:
        # Only the scoped directory can say whether a review is needed or a
        # page is live. Settings and older clients get a neutral heading.
        shown = shown._replace(title="Articles page", words="")
    if private and guarded and state == GETTING_READY:
        shown = shown._replace(title="Preparing your preview", words=shown.words if shown.words not in (_WORKING, _LONGER) else "",
                               page="You can keep writing and come back here to check progress.")
    words = " ".join(filter(None, (shown.words, shown.page, _SAMPLES if found and found["pictures"] else "")))
    return {"newPath": True, "state": state, "title": shown.title, "words": words, "button": shown.button, "other": shown.other,
            "choices": _choices(job) if may and state == NEEDS_YOU and job else [], "website": _about(website) if private and there else None,
            "found": found, "canChange": may,
            "canStartOver": may and there and website.known and state != LEAVING and not holds_ours(connection),
            "pollAfterMs": _SOON if any(each and each["busy"] for each in (shown.button, shown.other)) else _LATER if state in (NEEDS_YOU, WE_ARE_ON_IT) else _SELDOM}


def says(website: Website, organization, user) -> Tuple[str, _Shown]:
    """Where a website stands for its founder, and what this page says then. Asking changes nothing."""
    state, job = website.standing["state"], website.job
    if state == NEEDS_YOU and job is None:
        return state, _Shown(website.standing["words"], _TRY_AGAIN, _REPOSITORY, title="Check your website")
    if state in (NEEDS_YOU, WE_ARE_ON_IT) and job.kind == WebsiteJob.DISCONNECT:
        state = LEAVING
    shown = _SHOWN[state](website, job)
    if shown is _FIRST:
        shown = _first(organization, user)
    elif website.connection and shown.other is _CHECK:
        why = _STILL_NOT.get(trips.last(organization, user), "")
        shown = shown._replace(words=f"{shown.words} {why}".strip())
    return state, shown._replace(title=shown.title or _TITLES[state])


# --- one or two sentences and what to press, for each state --------------------------------------------------------

_FIRST = _Shown(CONNECT, _GITHUB)
_ASK_WHICH = _Shown(WHICH, _REPOSITORY, _GITHUB)
#: They connected it before there was this app.
_ONE_PRESS = _Shown("We get websites ready in a better way now. One press, and we find the right place for your articles. Nothing on your website "
                    "changes before you publish.", button("Get it ready", "try_again"), _REPOSITORY, title="Let's get your website ready",
                    in_short="We get websites ready in a better way now, and find the right place for your articles. Nothing on your website "
                             "changes before you publish.")
_NO_ANSWER = "GitHub didn't answer just now. Wait a minute, then try again."
_NOT_FINISHED = _Shown("GitHub didn't finish connecting. Please try again.", button("Try again", "sign_in"), _GITHUB)
#: How a trip to GitHub ended that brought no website. Any other end leaves them with the question which repository it is.
_AFTER_A_TRIP = {
    github.CANCELLED: _Shown("GitHub setup was cancelled. Your saved work is unchanged.", _GITHUB, _CHECK),
    github.NO_REPO: _Shown("We can't see your website's code on GitHub yet. Give MLAI access to it.", _GIVE, _CHECK),
    github.REPOSITORY_ACCESS: _Shown("We couldn't open your website's code on GitHub. Give MLAI access to it, and we carry on.", _GIVE, _CHECK),
    github.OWNED_ELSEWHERE: _Shown(Taken.WORDS, _REPOSITORY, _GITHUB), github.UNAVAILABLE: _Shown(_NO_ANSWER, button("Try again", "sign_in"), _GITHUB),
    **dict.fromkeys((github.AUTHORIZATION_FAILED, github.STATE_EXPIRED, github.STARTUP_CHANGED), _NOT_FINISHED)}
#: The same for a website that only needs its access back.
_STILL_NOT = {**dict.fromkeys((github.NO_REPO, github.MULTIPLE_REPOS, github.REPOSITORY_ACCESS), "We can't open your project yet. Give MLAI access to it."),
              github.UNAVAILABLE: _NO_ANSWER, github.AUTHORIZATION_FAILED: _NOT_FINISHED.words}


def _not_connected(website: Website, job: Optional[WebsiteJob]) -> _Shown:
    if action := website.standing["action"]:
        return _access(website, website.standing["words"], leads(action))
    return _ONE_PRESS if website.begins_here else _FIRST


def _first(organization, user) -> _Shown:
    """They may have been to GitHub before, and be only half way."""
    config = OrganizationContentConfig.objects.filter(organization=organization).first()
    asked, trip = (github_owner_requests.wait_status(config, user=user) or {}).get("state"), trips.last(organization, user)
    if asked == "waiting":
        return _Shown(OWNER, None, _GITHUB)
    if trip in _AFTER_A_TRIP:
        return _AFTER_A_TRIP[trip]
    if asked == "ambiguous" or trip == github.MULTIPLE_REPOS or user_github_installations(user):
        return _ASK_WHICH
    return _Shown(_ON_GITHUB, _GITHUB, _CHECK, in_short="Finish on GitHub, and we carry on here.") if trip else _FIRST


def _access(website: Website, words: str, press: Button) -> _Shown:
    """We can't open their code any more. They may have been to GitHub for that already."""
    return _Shown(words, press, _CHECK)


def _getting_ready(website: Website, job: WebsiteJob) -> _Shown:
    if hours := queue.begins_tomorrow(job):
        return _Shown(_TOMORROW.format(hours=hours), busy("Waiting for its turn"), page=_LEAVE)
    if minutes := queue.minutes_in_line(job):
        return _Shown(_IN_LINE.format(minutes=minutes), busy("Waiting for its turn"), page=_LEAVE)
    late = ((job.state == WebsiteJob.QUEUED and job.attempts > 1) or job.updated_at < timezone.now() - _LONG
            or job.created_at < timezone.now() - timedelta(minutes=90))
    words, in_short = (_LONGER, _LONGER_IN_SHORT) if late else (_WORKING, _WORKING_IN_SHORT)
    return _Shown(words, busy("Getting it ready", job.step) if job.step else busy("Starting"), page=_LEAVE, in_short=in_short)


def _ready(website: Website, job: Optional[WebsiteJob]) -> _Shown:
    page = next((row for row in website.on if row.kind == WebsiteChange.SETUP and row.made.get("files")), None)
    if not (website.brings_page or page) or website.lists_its_own:
        words = BESIDE
    else:
        words = WITH_THE_FIRST if website.brings_page else _LIVE if page.imported or page.landed.get("seen_live_at") else _IN_CODE
    other = None
    last = last_connect(website.connection)
    if last and last.state not in queue.ENDED:              # They corrected the address.
        other = busy("Opening your website")
    elif not website.facts.get("address"):
        words += " " + (_NOT_OPENED.format(address=_short(website.site)) if website.site else _NO_ADDRESS)
        other = button("Correct the address" if website.site else "Add the address", "address")
    elif differs := looks_different(website.facts, website.rows):
        words, other = f"{words} {differs}", _REPOSITORY
    return _Shown(words, button("Write an article", "articles"), other)


def _needs_you(website: Website, job: WebsiteJob) -> _Shown:
    words, action, detail = website.standing["words"], website.standing["action"], _detail(job)
    if action and action["does"] == CHOOSE:
        if _choices(job):
            return _Shown(_SEVERAL, None, _REPOSITORY)
        return _Shown(f"{detail} {_CHOOSE_AGAIN}" if detail else words, _REPOSITORY, _TRY_AGAIN)
    words = f"{words} {detail}".strip()
    if action is None:
        return _Shown(words, _TRY_AGAIN)
    if action["does"] == RECONNECT:
        return _access(website, words, leads(action))
    return _Shown(words, leads(action), None if job.problem in queue.SEEN_AT_ONCE else _TRY_AGAIN)


def _on_us(website: Website, job: WebsiteJob) -> _Shown:
    return _Shown(website.standing["words"], _TRY_AGAIN if job.problem == "our_machine" else None)


def _cannot(website: Website, job: WebsiteJob) -> _Shown:
    elsewhere = button("Correct the address", "address") if job.problem == "host_takes_nothing" else _REPOSITORY         # It may have moved.
    return _Shown(f"{website.standing['words']} {_detail(job)}".strip(), elsewhere, _TRY_AGAIN)


def _leaving(website: Website, job: WebsiteJob) -> _Shown:
    """Its buttons are the ones of ``ways_out.py``."""
    _, words, first, _ = on_its_way(website, job)
    return _Shown(words, first if first and first["busy"] else None, in_short="" if job.problem else "We'll tell you when it's done.")


_SHOWN = {NOT_CONNECTED: _not_connected, GETTING_READY: _getting_ready, READY: _ready, NEEDS_YOU: _needs_you, WE_ARE_ON_IT: _on_us, CANNOT: _cannot,
          LEAVING: _leaving}


# --- the rest ------------------------------------------------------------------------------------------------------

def _detail(job: WebsiteJob) -> str:
    """What the worker found out about their problem, in one sentence to them."""
    return str((job.result or {}).get("detail") or "").strip()


def _choices(job: WebsiteJob) -> List[Dict[str, str]]:
    """The websites in one repository, each by its folder."""
    folders = (job.result or {}).get("choices") or () if job.problem == CHOOSE else ()
    return [{"folder": str(folder), "text": str(folder) or "The top folder"} for folder in folders]


def _about(website: Website) -> Dict[str, str]:
    connection, seen = website.connection, website.facts.get("build") or {}
    return {"address": _short(website.site), "link": website.site, "repository": connection.github_repo, "branch": connection.branch,
            "folder": connection.app_root or str(seen.get("folder") or ""), "host": HOSTS.get(website.host, "")}


def _found(website: Website, user, company_id) -> Dict[str, Any]:
    """Where the articles go, and how that looks: pictures, and the pages themselves to open, as they were built."""
    # One that only looked at a corrected address has none.
    connects = WebsiteJob.objects.filter(connection=website.connection, kind=WebsiteJob.CONNECT, state=WebsiteJob.DONE, result__has_key="pictures")
    if job_id := (website.facts.get("destination") or {}).get("job_id"):
        connects = connects.filter(pk=job_id)
    pictures, pages = connects.order_by("-created_at").values_list("result__pictures", "result__pages").first() or ((), ())
    if authority.protected(website.connection):
        from .directory_page import captures
        from .files import folder_of

        # Only serve artifacts of this run, including the sample and comparison views.
        run = connects.first() if job_id else None
        folder = folder_of(run) if run else ""
        listing_path = str(website.facts.get("articles_at") or "").rstrip("/")
        own = lambda each: (folder and isinstance(each, dict) and isinstance(each.get("page"), str)
                            and each.get("width") in ("phone", "computer", 390, 1280) and isinstance(each.get("address"), str)
                            and each["address"].startswith(folder) and "/" not in each["address"][len(folder):])
        pictures = [each for each in pictures or () if own(each) and each["page"].rstrip("/") != listing_path]
        pictures.extend(captures(website.connection, website.record))
        pages = [each for each in pages or () if own(each)]
    listing = str(website.facts.get("articles_at") or "")
    names = {"": "Your home page", listing.rstrip("/"): "Your articles page"}
    return {"articlesAt": f"{_short(website.site)}/{listing.strip('/')}".rstrip("/") if website.site else listing,
            "pictures": [{**each, "text": names.get(each["page"].rstrip("/"), "How an article looks")} for each in files.shown(pictures or ())],
            "pages": _to_open(website, pages or (), user, company_id)}


def _to_open(website: Website, pages, user, company_id) -> List[Dict[str, Any]]:
    """The app that shows an article shows these as well. Without it, or on a bad day, there are the pictures."""
    if not (pages and company_id and apps.is_installed("founder_articles")):
        return []
    from founder_articles import built

    return built.links(pages, place_of(website), user=user, company_id=company_id)


def _short(address: str) -> str:
    """An address as people say it."""
    found = urlsplit(address)
    return f"{found.netloc.removeprefix('www.')}{found.path.rstrip('/')}"
