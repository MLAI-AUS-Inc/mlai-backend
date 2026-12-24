"""A picture the founder has, put into an article from their computer or phone.

The article's page sends it already made smaller. Here it is read once more and written anew, so that what is kept is a
picture and nothing else: not a file that only calls itself one, and not where and when a photo was taken. From then on it is
a picture like any other: undo takes it out, and publishing copies it into the founder's own repository.
"""
from __future__ import annotations

from base64 import b64decode
import hashlib
from io import BytesIO
import logging
from pathlib import PurePath
from typing import Any, Mapping, NamedTuple
from uuid import uuid4

from . import asked, store
from .document import PICTURE, new_id, shown_picture, web_name
from .edits import NoSuchPart
from .models import Article, ArticleEdit

logger = logging.getLogger(__name__)
SIZES = (1600, 1300, 1000)  # The width. The largest one in which the picture is light enough for a page counts.
LIGHT = 400_000
# All pictures of an article travel to the founder's repository in one change, and one change holds at most 6 MB.
TOGETHER = 4_500_000
ENDINGS = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}
NOT_ONE = "That file can't be used as a picture. Try a JPG or a PNG."
TOO_LARGE = "That picture is too large. Try a smaller one."
NOT_KEPT = "Your picture could not be saved. Please try again."
FULL = "This article has as many pictures as fit in one article. Take one out to add another."


class Made(NamedTuple):
    data: bytes
    kind: str
    width: int
    height: int


def made_from(data: Any) -> Made:
    """The picture as a website gets it: upright, still, and light enough to load quickly."""
    from content_factory.author_photos import AuthorPhotoError, open_photo

    try:
        raw = b64decode(str(data).partition(";base64,")[2], validate=True)
        picture = open_photo(raw)
    except AuthorPhotoError as exc:
        if exc.status >= 500:
            raise asked.NotPossible(NOT_KEPT, exc.status) from exc
        raise asked.NotPossible(TOO_LARGE if exc.code == "author_photo_too_large" else NOT_ONE, 400) from exc
    except ValueError as exc:
        raise asked.NotPossible(NOT_ONE, 400) from exc
    # A drawing, a logo or a screenshot stays exactly as sharp as it is when that is light enough.
    kinds = [*(["PNG"] if raw.startswith(b"\x89PNG") else []), "WEBP" if picture.mode == "RGBA" else "JPEG"]
    for size in SIZES:
        picture.thumbnail((size, 3 * size))  # A tall one, such as a drawing that is read from the top down, stays readable.
        for kind in kinds:
            written = BytesIO()
            picture.save(written, format=kind, **({} if kind == "PNG" else {"quality": 82, "optimize": True, "progressive": True}))
            made = Made(written.getvalue(), kind, *picture.size)
            if len(made.data) <= LIGHT:
                return made
    return made


def _stored(article: Article, made: Made) -> str:
    from core.firebase_utils import upload_file_to_storage

    try:
        return upload_file_to_storage(BytesIO(made.data), f"article-pictures/{article.pk}/{uuid4().hex}.{ENDINGS[made.kind]}",
                                      content_type=f"image/{made.kind.lower()}")
    except Exception as exc:
        logger.exception("A founder's picture for article %s could not be stored.", article.pk)
        raise asked.NotPossible(NOT_KEPT, 502) from exc


def _weight(document: Mapping, *, without: str) -> int:
    """How much the pictures of the article weigh together, but for the one in the place ``without``."""
    shown = {document["author"]["picture"], *(part["picture"] for part in document["parts"] if part["kind"] == PICTURE and part["id"] != without)}
    if without != "main-picture":
        shown.add(document["main_picture"])
    return sum(document["pictures"][key]["bytes"] for key in shown if key)


def put_in(article: Article, part_id: str, own: Mapping, *, add: bool, number: int, press: str, user) -> store.Saved:
    """Show the picture in place of the one in ``part_id``. With ``add`` it gets a new place after that part, or before the first."""
    before = store.again(article, press)
    if before:
        return before
    if not (add and not part_id) and not asked.has_place(article.document, part_id, asked.ADD_PICTURE if add else asked.NEW_PICTURE):
        raise NoSuchPart("The place for that picture is no longer in the article.")
    if not add and not article.working.get(part_id, {"failed": True}).get("failed"):
        raise asked.NotPossible("A new picture is already being made here.")
    asked.stop_too_many(article)
    made, key = made_from(own.get("data")), "own-" + press[:16]
    if len(made.data) + _weight(article.document, without="" if add else part_id) > TOGETHER:
        raise asked.NotPossible(FULL)
    name = web_name(PurePath(str(own.get("name") or "")).stem, title="picture")
    keep = {"do": "keep-picture", "id": key, "picture": {
        "url": _stored(article, made), "name": f"{name[:60].strip('-')}.{ENDINGS[made.kind]}", "sha256": hashlib.sha256(made.data).hexdigest(),
        "bytes": len(made.data), "type": f"image/{made.kind.lower()}", "width": made.width, "height": made.height,
        # Nobody has said yet what it shows. The words under the old picture stay until the founder changes them.
        "caption": "" if add else shown_picture(article.document, part_id).get("caption", "")}}
    show = ({"do": "add", "after": part_id, "part": {"id": new_id(), "kind": PICTURE, "picture": key}} if add
            else {"do": "show-picture", "part": part_id, "picture": key})
    if part_id in article.working and not add:
        store.forget(article.pk, [part_id])  # That one could not be made there is old news now.
    return store.edit(article.pk, [keep, show], number=number, press=press, user=user, kind=ArticleEdit.PICTURE, own=True)
