"""What older apps show about a website that this app looks after.

They have a list of setup steps, and the last one is the articles page. It says where the website stands in the few words
that those apps know, and sends the founder to the website page for the rest.
"""
from __future__ import annotations

from typing import Any, Dict

from .state import CANNOT, GETTING_READY, LEAVING, NEEDS_YOU, READY, WE_ARE_ON_IT, state_of
from .words import ADDRESS, CHOOSE, LINK, RECONNECT

_FACT = {READY: "verified", GETTING_READY: "working", LEAVING: "working", WE_ARE_ON_IT: "fixing"}
_ASK = {RECONNECT: "authorize_github", CHOOSE: "choose_repository", ADDRESS: "add_website", LINK: "deploy_site"}


def articles_page(connection) -> Dict[str, Any]:
    """The step of the articles page, as ``founder_setup_state`` knows it."""
    now = state_of(connection)
    if now["state"] == READY:
        from .directory_jobs import protected, verified_here
        from .models import WebsiteSetup
        record = WebsiteSetup.objects.filter(pk=connection.pk).only("facts").first()
        if protected(record) and not verified_here(record, connection):
            return {"articlesPage": "ask", "articlesPageAsk": "set_up_articles_page", "askLabel": "Review your Articles page"}
    if now["state"] in _FACT:
        return {"articlesPage": _FACT[now["state"]]}
    if now["state"] == CANNOT:
        return {"articlesPage": "ask", "articlesPageAsk": "choose_repository"}
    if now["state"] == NEEDS_YOU:
        action = now["action"] or {"does": "", "text": "Try again", "link": ""}
        ask = _ASK.get(action["does"], "set_up_articles_page")
        return {"articlesPage": "ask", "articlesPageAsk": ask, "askUrl": action["link"] or None, "askLabel": action["text"]}
    return {"articlesPage": "not_started"}
