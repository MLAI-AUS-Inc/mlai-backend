"""What the home of a startup says about its website, where one card has to do for everything.

An article that is under way keeps that card, and gets one sentence about the website beside it. When none is, the card is
about the website, as long as something goes on there or waits for its founder. ``content_factory.founder_journey`` chooses.
The words are the ones of the website's own page (``shown_website.says``), and a button opens that page.
"""
from __future__ import annotations

from typing import NamedTuple, Optional

from content_factory.article_placements import shown_articles

from . import publishing, shown_website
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
_TOLD = "We'll tell you when it's ready."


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
    if standing(publishing.connection_of(organization))[0]["state"] == READY:
        return OnHome()
    website = publishing.Website(organization, older=True)
    state, said = shown_website.says(website, organization, user)
    words, reason = said.in_short or said.words, website.standing["words"]
    by_itself = _by_itself(state, said, words, website.standing)
    if by_itself:
        return by_itself if may else by_itself._replace(card=None)
    if not may:
        return OnHome()
    if state in _WAITS:
        press, beside = _WAITS[state]
        return OnHome(Card(said.title, words, press), beside, reason)
    if website.begins_here:
        return OnHome(Card(said.title, words, said.button["text"]), _GET_READY)
    return _not_connected(said, reason, began=began, articles=_has_articles(organization))


def _by_itself(state: str, said, words: str, stands) -> Optional[OnHome]:
    """What goes on there without anybody. None when nothing does, or it waits for its founder."""
    if state == GETTING_READY:
        return OnHome(Card(said.title, f"{said.words} {_TOLD}"), words, meanwhile=True)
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
    return OnHome(Card(_TITLE, body, "Connect your website"), beside, reason)


def _has_articles(organization) -> bool:
    """Whether they have an article here, also one from before that they still see."""
    return bool(publishing._articles(organization)[:1]) or shown_articles(organization).exists()
