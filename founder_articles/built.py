"""A founder's own website with something new on it, as it was really built, before visitors see any of it.

A worker builds the website with every finished article to check it, and saves the pages that matter while it is open: the
article, the articles page that lists it, and the home page when a website is connected (content-factory, decision
2026-12-24-built-pages). Here they are shown to the people of that startup. Such a page can't be edited: ``page.py`` has
the one for that. It holds one script, ours, so that a link to another page of these leads there. See ``built.js`` and ``menus.js``.
"""
from __future__ import annotations

from functools import lru_cache
import json
import logging
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional
from urllib.parse import quote

from django.core import signing
from django.core.cache import cache

from . import website
from .lease import may_read
from .publishing import version

logger = logging.getLogger(__name__)
SALT = "founder-built-page-v1"
LIFETIME = 6 * 3600
_SAME = 3 * 3600                        # An address stays the same for this long, so a screen that asks again doesn't load the page again.
_SOON, _LATER = 4_000, 60_000           # Milliseconds until a screen asks again while it is being built, and while it waits for tomorrow.
_COMPUTER = 1280                        # How wide the worker has a page open for a computer.
_ABOUT = {"article": "How an article looks", "articles": "Your articles page", "home": "Your home page"}

ON_IT = "This is your own website with this article on it."
YOURS = f"{ON_IT} Visitors don't see any of it before you publish."
GOING_LIVE = f"{ON_IT} We are putting it online now."
NOT_YET = f"{ON_IT} It isn't online yet."
LIVE = f"{ON_IT} It is live."
LIVE_THERE = "This article is live on your website. Open it there to see how it looks."
BEFORE = "This is from before your last changes."
BUILDING = "We are building your website with this article on it. That takes a few minutes, and you can leave this page."
AGAIN = f"{BEFORE} We are building it again, which takes a few minutes."
IN_LINE = "We are building other websites right now, and begin with yours in about {minutes} minutes. You can leave this page."
TOMORROW = "We built as many websites today as we can in one day, and begin with yours in about {hours}. You can publish before that."
NOTHING_YET = "There is no preview of this article as it is now."
NOT_KEPT = "We built your website with this article, but couldn't keep the pages to show you. We try again after your next change."
NOT_NOW = "We can't build your website with this article just now. Open the preview again in a few minutes."
CONNECT = "Connect your website to see this article on it."
#: Before that, the website itself has to be ready. In every other state its own words say what it needs.
_AT_WORK = {"leaving": "Your website is being disconnected.",
            "getting_ready": "We are getting your website ready. Once that is done, you can open this article on it here."}


def of_article(article, *, user, company_id) -> Dict[str, Any]:
    """What a screen shows of an article on the built website: ``state``, one sentence, and the ``pages`` to open. While a
    newer version is being built, the one from before is there."""
    found, now = website.tried(article), version(article)
    site = found.get("website") or {"state": "not_connected"}
    pages = links(found.get("pages") or (), site, user=user, company_id=company_id, article="Your article")
    state, newest = found.get("state") or "", bool(pages) and found.get("version") == now
    publishing = bool(found.get("publishing"))  # Publish stands on the same screen, and says there what is in the way.
    if state == "waiting" and not publishing:
        words = " ".join([BEFORE] * bool(pages and not newest) + [found["words"]])
    elif newest and found.get("live"):          # Whatever is at work now, these pages are the article as it is.
        words = LIVE
    elif newest and publishing:
        words = NOT_YET if state == "waiting" else GOING_LIVE
    elif newest:                                # Once it is in their code, what stands beside Publish says why nobody found it yet.
        words = ON_IT if found.get("in_code") else YOURS
    elif state == "waiting":
        words = BEFORE if pages else NOTHING_YET
    elif state == "working" and found.get("tomorrow"):
        words = " ".join([BEFORE] * bool(pages) + [TOMORROW.format(hours=found["tomorrow"])])
    elif state == "working" and found.get("minutes"):
        words = " ".join([BEFORE] * bool(pages) + [IN_LINE.format(minutes=found["minutes"])])
    elif state == "working":
        words = AGAIN if pages else BUILDING
    elif pages:
        words = BEFORE
    elif found.get("live"):
        words = LIVE_THERE
    elif site["state"] != "ready":
        words = _AT_WORK.get(site["state"]) or site.get("words") or CONNECT
    else:
        words = NOT_KEPT if state == "done" else NOT_NOW
    return {"state": {"working": "building", "waiting": "waiting"}.get(state, "ready" if pages else "none"), "words": words, "step": found.get("step") or "",
            "version": now, "builtVersion": (found.get("version") or "") if pages else "",
            "newest": newest, "builtAt": found.get("at") if pages else None, "link": found.get("live") or "", "pages": pages,
            "pollAfterMs": 0 if state != "working" else _LATER if found.get("tomorrow") else _SOON}


def links(kept: Iterable[Mapping[str, str]], site: Mapping[str, str], *, user, company_id, article: str = "") -> List[Dict[str, Any]]:
    """The pages that were kept of a check, each with an address for a computer's and a phone's width. ``site`` says where the
    website is, ``home``, and its articles page, ``articles_at``. ``article`` is what the page of the article is called."""
    kept = [each for each in kept if each.get("address")]
    places, listing = [*dict.fromkeys(each["page"] for each in kept)], str(site.get("articles_at") or "").rstrip("/") or "/"
    found = []
    for place in places:
        name = "articles" if place == listing else "home" if place == "/" else "article"
        found.append({"name": name, "text": article if article and name == "article" else _ABOUT[name], "place": place, **{
            each["width"]: _address({"file": each["address"], "width": each["width"], "home": str(site.get("home") or "").rstrip("/"),
                                      "places": places, **({"directory": each["directory"]} if "directory" in each else {})}, user, company_id)
            for each in kept if each["page"] == place}})
    return sorted(found, key=lambda page: [*_ABOUT].index(page["name"]))


def _address(about: Mapping[str, Any], user, company_id, moment: Optional[int] = None) -> str:
    grant = {**about, "user": user.pk, "company": str(company_id)}

    def to(token: str) -> str:
        return f"/api/v1/my-startup/built-page/{quote(token, safe='')}/"
    if "directory" in about:                    # These carry the decision they belong to, so they are never one of those kept below.
        from website_adapter.directory_previews import moment_of, sign

        return to(sign(grant, SALT, moment or moment_of(about["directory"], user, company_id)))
    return cache.get_or_set(f"founder_articles:built:{user.pk}:{company_id}:{about['file']}",
                            lambda: to(signing.dumps(grant, salt=SALT, compress=True)), _SAME)


def directory_link(snapshot, key, width, home, places, user, company_id, moment):
    """The address of a page of a directory's preview, good for two hours from ``moment``."""
    return _address({"file": snapshot, "directory": key, "width": "computer" if width == _COMPUTER else "phone",
                     "home": home, "places": places}, user, company_id, moment)


def redeem(token: str, nonce: str) -> Optional[str]:
    """The page behind an address, while that is good and the person may still see this startup. Our storage may be away."""
    from content_factory.website_models import WebsiteConnection
    from core.models import User
    from website_adapter import files

    try:
        grant = signing.loads(token, salt=SALT, max_age=LIFETIME)
        user = User.objects.filter(pk=grant["user"], is_active=True).first()
        owner = WebsiteConnection.objects.filter(pk=grant["file"].split("/")[1]).values_list("organization_id", flat=True).first()
        if user is None or owner is None or not may_read(user, grant["company"], owner):
            return None
        if "directory" in grant:
            from website_adapter.directory_previews import valid
            signing.loads(token, salt=SALT, max_age=7200)
            if not valid(grant, owner):
                return None
        return shown(files.page_at(grant["file"]), width=grant["width"], home=grant["home"], places=grant["places"], nonce=nonce)
    except (signing.BadSignature, KeyError, IndexError, TypeError, ValueError):
        return None
    except Exception:
        logger.exception("A built page could not be read.")
        return None


def shown(page: str, *, width: str, home: str, places: Iterable[str], nonce: str) -> str:
    """The page with our script. Nothing of the website may run or send the reader elsewhere: it was saved that way, and the
    rules that it is sent with say so too. Seen on a phone, the page for a computer stays as wide as that, and is only smaller."""
    page = re.sub(r"<meta\b[^>]*http-equiv[^>]*>|<base\b[^>]*>|<script\b.*?</script\s*>", "", page, flags=re.I | re.S)
    if width == "computer":
        page = re.sub(r"<meta\b[^>]*\bname=.?viewport\b[^>]*>", "", page, flags=re.I)
        page = re.sub(r"<head\b[^>]*>", lambda head: f'{head[0]}<meta name="viewport" content="width={_COMPUTER}">', page, count=1, flags=re.I)
    start = json.dumps({"home": home, "places": [*places]}, separators=(",", ":")).replace("<", "\\u003c")
    ours = f'<script type="application/json" id="mlai-start" nonce="{nonce}">{start}</script><script nonce="{nonce}">{_ours()}</script>'
    end = page.rfind("</body>")                 # A browser wrote this page, so it says that in small letters.
    return page[:end] + ours + page[end:] if end >= 0 else page + ours


@lru_cache(maxsize=None)
def _ours() -> str:
    return "".join(Path(__file__).with_name(name).read_text(encoding="utf-8") for name in ("menus.js", "built.js"))
