"""How the pictures in a startup's new articles look, and what the founder chose about it.

Content Factory orders every picture (its ``docs/decisions.md``, 2027-01-02-picture-plan). It asks here for the look and for what the
last main pictures showed, so that no two are alike. The look comes from the startup's own website (``website_adapter.own_pictures``)
unless the founder chose the standard one, or one of their own, in words or with pictures they like. Their choice is kept beside the
voice, in ``pillar_strategy["article_pictures"]``, so it is still there after they connect another website:

    {"choice": "website|standard|own", "own": {"plan", "words", "at"}, "examples": {"own": {"of", "url", "alt"}},
     "making": {"job", "kind": "own|example", "which", "of", "words", "at"}, "failed": "...", "today": {"day", "made"}}

Articles that are written already keep their pictures.
"""
from __future__ import annotations

from base64 import b64decode, b64encode
from datetime import timedelta
import hashlib
from io import BytesIO
import json
import logging
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

logger = logging.getLogger(__name__)

KEY = "article_pictures"
WEBSITE, STANDARD, OWN = CHOICES = ("website", "standard", "own")
EXAMPLE = "example"
EARLIER = 10                    # Main pictures that the next one should not look like.
MOST_LIKED, LONGEST = 6, 600
A_DAY = 10                      # Each costs us a few cents, and the founder nothing.
_TOO_LONG = timedelta(minutes=15)
_SIDE, _LARGEST = 768, 290_000  # Pixels and bytes of a picture they like: enough to see its style.
_STANDARD = "candid photos of everyday moments"
SORRY = "That didn't work. Please try again."


class NotPossible(Exception):
    """It can't be done. The words can be shown to a founder."""

    def __init__(self, words: str, status: int = 409):
        super().__init__(words)
        self.status = status


def on(organization) -> bool:
    """Whether the pictures of this startup are made the new way. Only for the rollout."""
    allowed = getattr(settings, "ARTICLES_OWN_PICTURES_ORGANIZATIONS", ())
    return bool(organization and organization.pk) and ("automatic" in allowed or str(organization.pk) in allowed)


# --- what is kept --------------------------------------------------------------------------------------------------

def _config(organization):
    from .models import OrganizationContentConfig

    return OrganizationContentConfig.objects.select_related("website_connection").filter(organization=organization).first()


def _kept(config) -> Dict[str, Any]:
    strategy = config.pillar_strategy if config else None
    kept = strategy.get(KEY) if isinstance(strategy, dict) else None
    return dict(kept) if isinstance(kept, dict) else {}


def _change(organization, edit: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]) -> None:
    """Change what is kept, and nothing beside it. ``edit`` gives None when there is nothing to change after all."""
    from organizations.models import Organization

    from .models import OrganizationContentConfig

    with transaction.atomic():
        Organization.objects.select_for_update().only("pk").get(pk=organization.pk)
        config, _ = OrganizationContentConfig.objects.select_for_update().get_or_create(organization=organization)
        changed = edit(_kept(config))
        if changed is not None:
            config.pillar_strategy = {**(config.pillar_strategy if isinstance(config.pillar_strategy, dict) else {}), KEY: changed}
            config.save(update_fields=["pillar_strategy", "updated_at"])


def chosen(pillar_strategy: Any) -> bool:
    """Whether the founder ever chose a look by hand."""
    kept = pillar_strategy.get(KEY) if isinstance(pillar_strategy, dict) else None
    return isinstance(kept, dict) and kept.get("choice") in CHOICES


def _plan(found: Any) -> Dict[str, Any]:
    plan = found.get("plan") if isinstance(found, dict) else None
    return plan if isinstance(plan, dict) and plan.get("in_short") else {}


def _look(kept: Mapping, seen: Mapping) -> tuple[str, Dict[str, Any]]:
    """Which look counts now, and its plan. The standard one has none."""
    choice = kept.get("choice") or WEBSITE
    plan = _plan(kept.get("own")) if choice == OWN else _plan(seen) if choice == WEBSITE and seen.get("found") == "style" else {}
    return (choice, plan) if plan else (STANDARD, {})


def _sign(plan: Mapping) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:16]


# --- for Content Factory -------------------------------------------------------------------------------------------

def for_writer(organization) -> Optional[Dict[str, Any]]:
    """What the next article's pictures have to look like. None for a startup whose pictures are ordered the older way. Nobody's
    article waits for it or fails because of it."""
    if not on(organization):
        return None
    try:
        collect(organization)
        config = _config(organization)
        from website_adapter import own_pictures

        connection = config.website_connection if config else None
        own_pictures.look(connection)
        return {"plan": _look(_kept(config), own_pictures.seen(connection))[1] or None, "earlier": earlier(organization)}
    except Exception:
        logger.exception("article_pictures_not_handed_out organization=%s", organization.pk)
        return None


def earlier(organization) -> List[str]:
    """What the main pictures of the last articles show, the newest first."""
    from founder_articles.models import Article

    found = []
    for document in Article.objects.filter(organization=organization).order_by("-created_at").values_list("document", flat=True)[:EARLIER]:
        picture = (document.get("pictures") or {}).get(document.get("main_picture")) or {}
        if words := str(picture.get("asked") or picture.get("alt") or "").strip():
            found.append(words[:300])
    return found


def website_connected(connection_id) -> None:
    """A website was connected a moment ago: see how its pictures look."""
    from website_adapter import own_pictures

    from .website_models import WebsiteConnection

    connection = WebsiteConnection.objects.select_related("organization").filter(pk=connection_id).first()
    if connection and on(connection.organization):
        own_pictures.look(connection, connected=True)


# --- for the founder's screen --------------------------------------------------------------------------------------

def screen(organization, *, can_edit: bool) -> Dict[str, Any]:
    """All that the screen shows. Every word of it comes from here, so the web, the Mac and the phone say the same."""
    from website_adapter import own_pictures

    collect(organization)
    config = _config(organization)
    kept, connection = _kept(config), config.website_connection if config else None
    looking = own_pictures.look(connection)
    seen = own_pictures.seen(connection)
    which, plan = _look(kept, seen)
    style, own, making = _plan(seen) if seen.get("found") == "style" else {}, _plan(kept.get("own")), kept.get("making") or {}
    example = (kept.get("examples") or {}).get(which) or {}
    fits = bool(plan) and example.get("of") == _sign(plan)
    about_website = _about_website(seen, looking=looking, connected=bool(connection) and connection.state == "connected")
    return {
        "chosen": which, "canEdit": can_edit, "looking": looking and not seen,
        "words": _will_be(plan) if kept.get("choice") in (STANDARD, OWN) else f"{about_website} {_will_be(plan)}",
        "choices": [
            {"id": WEBSITE, "title": "The style of our website", "possible": bool(style),
             "words": _sentence(style) if style else about_website},
            {"id": STANDARD, "title": "The standard look", "possible": True, "words": _sentence({"in_short": _STANDARD})},
            {"id": OWN, "title": "A look of our own", "possible": bool(own),
             "words": _sentence(own) if own else "Say how your pictures should look, or add some that you like."}],
        "ownWords": str((kept.get("own") or {}).get("words") or ""),
        "learnedFrom": own_pictures.shown(seen) if style else [],
        "example": {"url": example["url"], "alt": example.get("alt") or ""} if fits else None,
        "canMakeExample": can_edit and bool(plan) and not fits and not making,
        "making": "" if not making else "Making your new look…" if making.get("kind") == OWN else "Making an example…",
        "failed": "" if making else str(kept.get("failed") or ""), "mostPictures": MOST_LIKED, "mostWords": LONGEST,
    }


def _sentence(plan: Mapping) -> str:
    words = str(plan["in_short"]).strip().rstrip(".")
    return f"{words[:1].upper()}{words[1:]}."


def _will_be(plan: Mapping) -> str:
    return f"New article pictures will be {str(plan.get('in_short') or _STANDARD).strip().rstrip('.')}."


def _about_website(seen: Mapping, *, looking: bool, connected: bool) -> str:
    if not connected:
        return "Connect your website, and we look at the pictures on it."
    if not seen:
        return ("We're looking at the pictures on your website. It takes a few minutes, and you don't have to wait here." if looking
                else "We haven't looked at the pictures on your website yet.")
    return {"style": f"We looked at {seen.get('looked_at') or 'the'} pictures on your website.",
            "too_few": "Your website has too few pictures to copy a style from.",
            "too_different": "The pictures on your website all look different, so there is no one style to copy.",
            }.get(str(seen.get("found")), "We couldn't open your website to see its pictures. We'll try again tomorrow.")


def choose(organization, choice: str) -> None:
    """Take one of the looks that are there."""
    from website_adapter import own_pictures

    config = _config(organization)
    seen = own_pictures.seen(config.website_connection if config else None)
    if choice not in CHOICES:
        raise NotPossible("Choose one of the looks on this page.", 400)
    if choice == WEBSITE and not (seen.get("found") == "style" and _plan(seen)) or choice == OWN and not _plan(_kept(config).get("own")):
        raise NotPossible("That look isn't there yet.")
    _change(organization, lambda kept: {**kept, "choice": choice, "failed": ""})


def wish(organization, *, press: str, words: str, pictures: Sequence[Any]) -> None:
    """Make a look from what the founder says or shows. It is theirs once it is done. Until then nothing changes."""
    words = " ".join(str(words or "").split())
    if not words and not pictures:
        raise NotPossible("Say how your pictures should look, or add some that you like.", 400)
    if len(words) > LONGEST:
        raise NotPossible(f"Keep it to {LONGEST} characters.", 400)
    if not isinstance(pictures, (list, tuple)) or len(pictures) > MOST_LIKED:
        raise NotPossible(f"Add up to {MOST_LIKED} pictures.", 400)
    likes = [_small(picture) for picture in pictures]
    from website_adapter import own_pictures

    config = _config(organization)
    now = _look(_kept(config), own_pictures.seen(config.website_connection if config else None))[1]
    _start(organization, press, {"kind": OWN, "which": OWN, "words": words}, {"words": words, "likes": likes, "now": now})


def example(organization, *, press: str) -> None:
    """Make one picture in the look that counts now."""
    from website_adapter import own_pictures

    config = _config(organization)
    which, plan = _look(_kept(config), own_pictures.seen(config.website_connection if config else None))
    if not plan:
        raise NotPossible("There is no look of your own to make an example of yet.")
    _start(organization, press, {"kind": EXAMPLE, "which": which, "of": _sign(plan)}, {"plan": plan})


def _small(data: Any) -> str:
    """A small copy of a picture they like, without where and when it was taken. It is looked at once and not kept."""
    from .author_photos import AuthorPhotoError, open_photo

    try:
        picture = open_photo(b64decode(str(data).partition(";base64,")[2], validate=True))
    except AuthorPhotoError as exc:
        raise NotPossible("That picture is too large. Try a smaller one." if exc.code == "author_photo_too_large"
                          else "That file can't be used as a picture. Try a JPG or a PNG.", exc.status) from exc
    except ValueError as exc:
        raise NotPossible("That file can't be used as a picture. Try a JPG or a PNG.", 400) from exc
    from PIL import Image

    picture.thumbnail((_SIDE, _SIDE))
    if picture.mode == "RGBA":
        white = Image.new("RGB", picture.size, "white")
        white.paste(picture, mask=picture.getchannel("A"))
        picture = white
    for quality in (82, 60, 35):
        written = BytesIO()
        picture.save(written, format="JPEG", quality=quality, optimize=True)
        if len(written.getvalue()) <= _LARGEST:
            break
    return b64encode(written.getvalue()).decode("ascii")


def _start(organization, press: str, about: Mapping[str, Any], request: Mapping[str, Any]) -> None:
    from founder_articles import writer

    if not re.fullmatch(r"[A-Za-z0-9-]{8,40}", str(press or "")):
        raise NotPossible("Reload the page and try again.", 400)
    job, now, new = f"look-{organization.pk}-{press}"[:64], timezone.now(), []

    def begin(kept):
        if (kept.get("making") or {}).get("job") == job:
            return None
        if kept.get("making"):
            raise NotPossible("We're still making the last one.")
        today = kept.get("today") or {}
        made = today.get("made", 0) if today.get("day") == now.date().isoformat() else 0
        if made >= A_DAY:
            raise NotPossible("That's enough for one day. Try again tomorrow.")
        new.append(job)
        return {**kept, "making": {**about, "job": job, "at": now.isoformat()}, "failed": "", "today": {"day": now.date().isoformat(), "made": made + 1}}

    _change(organization, begin)
    if not new:
        return
    asked = {"job": job, "kind": "look", "domain": organization.domain or "startup", "title": organization.name or "Our startup", **request}
    answer = writer.ask(asked)
    if answer.status == 0:
        answer = writer.ask(asked)      # The same job starts once, however often it is sent.
    if answer.status >= 400:
        _ended(organization, job, lambda kept: {**kept, "failed": SORRY})
        raise NotPossible(SORRY)            # Not a 502: apps send those again by themselves, and each try counts.


def _ended(organization, job: str, then: Callable[[Dict[str, Any]], Dict[str, Any]]) -> None:
    def end(kept):
        if (kept.get("making") or {}).get("job") != job:
            return None
        return then({name: value for name, value in kept.items() if name != "making"})
    _change(organization, end)


def collect(organization) -> None:
    """Bring in what is ready. Nobody has to be looking for that: the next article asks too."""
    making = _kept(_config(organization)).get("making") or {}
    if not making:
        return
    from founder_articles import writer

    answer = writer.result(str(making.get("job")))
    status, result = (answer.body.get("status") if answer.status == 200 else ""), answer.body.get("result")
    picture, plan = (result.get("picture") or {}, _plan(result)) if isinstance(result, dict) else ({}, {})
    if status == "done" and picture.get("url") and (plan or making["kind"] == EXAMPLE):
        def done(kept):
            made = {"of": making.get("of") or _sign(plan), "url": picture["url"], "alt": str(picture.get("alt") or "")}
            kept = {**kept, "failed": "", "examples": {**(kept.get("examples") or {}), making["which"]: made}}
            if making["kind"] == OWN:
                kept.update(choice=OWN, own={"plan": plan, "words": making.get("words") or "", "at": timezone.now().isoformat()})
            return kept
        _ended(organization, making["job"], done)
    elif status in ("done", "failed"):
        why = str(answer.body.get("reason") or "") if status == "failed" else ""
        _ended(organization, making["job"], lambda kept: {**kept, "failed": why or SORRY})
    elif answer.status == 404 or (parse_datetime(str(making.get("at") or "")) or timezone.now() - 2 * _TOO_LONG) < timezone.now() - _TOO_LONG:
        _ended(organization, making["job"], lambda kept: {**kept, "failed": SORRY})
