"""What the home of a startup says about its website, where one card has to do for everything.

An article that is under way keeps that card, and gets one sentence about the website beside it. When none is, the card is
about the website, as long as something goes on there or waits for its founder. ``content_factory.founder_journey`` chooses.
The words are the ones of the website's own page (``shown_website.says``), and a button opens that page.
"""
from __future__ import annotations

from typing import Dict, NamedTuple, Optional

from content_factory.article_placements import shown_articles
from content_factory.website_models import WebsiteConnection
from integrations.services import github_owner_requests

from . import directory_jobs, is_leaving, publishing, shown_website
from .state import CANNOT, GETTING_READY, LEAVING, NEEDS_YOU, READY, WE_ARE_ON_IT, standing

_TITLE = "Your website isn't connected"
_SAFE = "Your articles are safe here. Connect it, and you can publish."
#: What to press while the website waits for its founder, and the sentence for a card about an article.
_NEEDS_THEM = ("See what it needs", "Your website needs something from you, under Website.")
_WAITS = {NEEDS_YOU: _NEEDS_THEM, LEAVING: _NEEDS_THEM,
          CANNOT: ("See what you can do", "We can't add articles to your website right now. See why, and what you can do, under Website.")}
_GET_READY = "Before you can publish, get your website ready. It is one press, under Website."
_FIRST_CONNECT = "Before you can publish, connect your website."
_FIRST_THEIR_OWNER = "Before you can publish, an owner of your GitHub organisation has to approve MLAI."
_LEAVES = "Your website is being disconnected."
_TOLD = "Return to Website to check progress."
_CONNECT, _HOW_FAR = "Connect your website", "See how it stands"
_WRITE_LATER = "Connect your website first, so that your article has a place to go."
_WRITE_LATER_OWNER = "An owner of your GitHub organisation has to approve MLAI first. Then we write for your website."
_WRITE_LATER_LEAVES = "Your website is being disconnected. You can write again once a website is connected."


class Card(NamedTuple):
    headline: str
    body: str
    button: str = ""                    # Opens the website's page. Without one there is nothing to do.


class OnHome(NamedTuple):
    """Nothing in it: there is nothing to say."""

    card: Optional[Card] = None         # For when nothing else is under way.
    beside: str = ""                    # One sentence for a card about something else.
    reason: str = ""                    # What stops the website. A card that says so already needs no sentence beside it.
    meanwhile: bool = False             # We are at work on it, and they can have an article written meanwhile.


def read(organization, user, *, may: bool, began: bool) -> OnHome:
    """``may``: this person can do something about the website. The others only get a sentence about what goes on by itself.
    ``began``: the startup had a website here before, or an article. Who has neither is new, and other cards lead them to
    their website.

    Home asks every few seconds, so this changes nothing and starts nothing."""
    connection = publishing.connection_of(organization)
    if standing(connection)[0]["state"] == READY:
        from .models import WebsiteSetup
        record = WebsiteSetup.objects.filter(pk=connection.pk).only("facts").first()
        data = directory_jobs.state(record)
        if directory_jobs.protected(record) and (data.get("pending") or not directory_jobs.current_decision(
                data.get("accepted", {}), organization) or data.get("targetRevision") != directory_jobs.target(connection)):
            words = "Review the Articles page under Website. You can keep writing in the meantime."
            return OnHome(Card("Review your Articles page", words, "Open Website" if may else ""), words, meanwhile=True)
        return OnHome()
    website = publishing.Website(organization, older=True)
    state, said = shown_website.says(website, organization, user)
    words, reason = said.in_short or said.words, website.standing["words"]
    by_itself = _by_itself(state, said, words, website.standing, guarded=directory_jobs.protected(website.record))
    if by_itself:
        return by_itself if may else by_itself._replace(card=None)
    if not may:
        return OnHome()
    if state in _WAITS:
        from founder_articles.nowhere import came_back

        press, beside = _WAITS[state]
        if state == CANNOT and (back := came_back(organization)):
            words, beside = f"{words} {back}", f"{beside} {back}"
        return OnHome(Card(said.title, words, press), beside, reason)
    if website.begins_here:
        return OnHome(Card(said.title, words, said.button["text"]), _GET_READY)
    return _not_connected(said, reason, began=began, articles=_has_articles(organization))


def _by_itself(state: str, said, words: str, stands, *, guarded=False) -> Optional[OnHome]:
    """What goes on there without anybody. None when nothing does, or it waits for its founder."""
    if state == GETTING_READY:
        tell = "" if guarded else f" {_TOLD}"
        return OnHome(Card(said.title, f"{said.words}{tell}"), words, meanwhile=True)
    if state == WE_ARE_ON_IT:
        words = f"About your website: {words}"
        return OnHome(Card(said.title, words), words, stands["words"], meanwhile=True)
    if state == LEAVING and stands["state"] != NEEDS_YOU:
        return OnHome(Card(said.title, words), _LEAVES)
    return None


def _not_connected(said, reason: str, *, began: bool, articles: bool) -> OnHome:
    """``reason`` is only there when we lost our access. Otherwise nothing is connected, or not any more."""
    if not (began or articles):
        return OnHome()
    nothing_new = said.words in (shown_website.CONNECT, shown_website.WHICH)            # From GitHub.
    body = _SAFE if articles and nothing_new else said.in_short or said.words
    beside = reason or (_FIRST_THEIR_OWNER if said.words == shown_website.OWNER else _FIRST_CONNECT)
    return OnHome(Card(_TITLE, body, _CONNECT), beside, reason)


def _has_articles(organization) -> bool:
    """Whether they have an article here, also one from before that they still see."""
    return bool(publishing._articles(organization)[:1]) or shown_articles(organization).exists()


def before_writing(config) -> Optional[Dict[str, str]]:
    """What has to happen at a startup's website before an article is written for it, and the button that leads there. None
    when they can write: also while we get it ready, and for a website from before this app, which only waits for one press.

    An article goes on its founder's own website, so nothing is written without one."""
    connection = config.website_connection
    if connection is None or connection.state == WebsiteConnection.State.DISCONNECTED:
        waits = (github_owner_requests.wait_status(config) or {}).get("state") == "waiting"
        return _first(_WRITE_LATER_OWNER, _HOW_FAR) if waits else _first(_WRITE_LATER, _CONNECT)
    if is_leaving(connection):
        return _first(_WRITE_LATER_LEAVES, _HOW_FAR)
    now = standing(connection)[0]
    if now["state"] == CANNOT:
        press, words = _WAITS[CANNOT]
        return _first(words, press)
    if connection.state == WebsiteConnection.State.REVOKED:
        return _first(now["words"] or _WRITE_LATER, _CONNECT)
    return None


def _first(words: str, press: str) -> Dict[str, str]:
    return {"words": words, "button": press}
