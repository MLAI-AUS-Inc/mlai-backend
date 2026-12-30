"""What a finished article is.

One plain dictionary holds the whole article: its title and description, the
author, the pictures, and the body as a list of parts. A part is one thing a
founder can point at: a paragraph, a heading, a list, a picture, a question.
Every part keeps its id for the life of the article, so a change, a note and an
undo always mean the same part.

``checked`` is the only way in. It copies what it knows, tidies the words,
drops what it does not know, and refuses what could not be shown or published.
"""
from __future__ import annotations

import re
import secrets
import unicodedata
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from . import inline

FORMAT = "mlai-document-1"
MAX_PARTS = 600
MAX_ITEMS = 200
MAX_COLUMNS = 12
MAX_WORDS = 20_000
MAX_CODE = 50_000
MAX_LINE = 1_000
LONGEST = {"title": 300, "description": 1_000, "seo_title": 300, "name": 200, "role": 200, "bio": 2_000}
MAX_PICTURES = 60
MAX_DOCUMENT = 1_500_000

ID = re.compile(r"[a-z][a-z0-9-]{1,39}")
TEXT, HEADING, LIST, QUOTE, TABLE, PICTURE, CODE, QUESTION, BUTTON, SOURCE, FILE = (
    "text", "heading", "list", "quote", "table", "picture", "code", "question", "button", "source", "file")
# The parts of the page around the body. They always exist, so they are never added, moved or removed.
FIXED = ("title", "description", "main-picture", "author")
NO_PICTURE = "We couldn't make this picture. Make it again at no cost, use your own, or leave it out."
AUTHOR_FIELDS = ("name", "role", "bio", "link", "picture")


class NotAnArticle(ValueError):
    """The article could not be kept. The message can be shown to a founder."""


def new_id() -> str:
    return "p" + secrets.token_hex(5)


def line(value: Any, *, longest: int = MAX_LINE) -> str:
    """Words for a place that holds one plain line, such as a title."""
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"[\x00-\x1f\x7f\u200b\u2060\ufeff]", " ", value).split())[:longest].strip()


def whole_line(value: Any, *, longest: int = MAX_LINE) -> str:
    """The same for what a founder types. Words that are cut here would still stand on the page, so too many are refused."""
    kept = line(value, longest=MAX_DOCUMENT)
    if len(kept) > longest:
        raise NotAnArticle(f"That is too long for this line. It can have up to {longest:,} characters.")
    return kept


def words(value: Any) -> str:
    """Words that may hold bold, italic, links and code."""
    if not isinstance(value, str):
        return ""
    if len(value) > MAX_WORDS:
        raise NotAnArticle("That text is too long for one paragraph. Split it into shorter ones.")
    return inline.tidy(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value))


def web_address(value: Any) -> str:
    """An https address, for things a page or a repository downloads."""
    link = inline.safe_link(value)
    return link if link.lower().startswith("https://") else ""


def _whole(value: Any) -> int:
    return value if type(value) is int and 0 <= value < 2 ** 40 else 0


def _items(value: Any) -> List[str]:
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise NotAnArticle("That list has too many lines.")
    return [item for item in (words(item) for item in value) if item]


def _table(part: Mapping) -> Dict[str, Any]:
    head, rows = part.get("head"), part.get("rows")
    if (not isinstance(head, list) or not 1 <= len(head) <= MAX_COLUMNS or not isinstance(rows, list)
            or len(rows) > MAX_ITEMS or any(not isinstance(row, list) for row in rows)):
        raise NotAnArticle("That table cannot be kept. Use a heading row and at most 12 columns.")
    width = len(head)
    return {"head": [words(cell).replace("  \n", " ") for cell in head],
            "rows": [[words(cell).replace("  \n", " ") for cell in [*row[:width], *[""] * (width - len(row))]] for row in rows]}


def checked_part(part: Any, *, pictures: Mapping, files: Mapping) -> Optional[Dict[str, Any]]:
    """One part in its kept form, or None when it holds nothing to read."""
    if not isinstance(part, Mapping):
        raise NotAnArticle("Part of this article could not be read.")
    kind = part.get("kind")
    kept: Dict[str, Any] = {"id": part.get("id"), "kind": kind}
    if not isinstance(kept["id"], str) or not ID.fullmatch(kept["id"]) or kept["id"] in FIXED:
        raise NotAnArticle("Part of this article could not be read.")
    if kind == TEXT:
        kept["text"] = words(part.get("text"))
        return kept if kept["text"] else None
    if kind == HEADING:
        level = part.get("level")
        kept.update(level=level if level in (2, 3, 4) else 2, text=words(part.get("text")).replace("  \n", " "))
        return kept if kept["text"] else None
    if kind == LIST:
        kept.update(ordered=part.get("ordered") is True, items=_items(part.get("items")))
        return kept if kept["items"] else None
    if kind == QUOTE:
        kept["items"] = _items(part.get("items"))
        return kept if kept["items"] else None
    if kind == TABLE:
        return {**kept, **_table(part)}
    if kind == PICTURE:
        if part.get("picture") not in pictures:
            raise NotAnArticle("A picture in this article is missing.")
        return {**kept, "picture": part["picture"]}
    if kind == CODE:
        text = part.get("text")
        if not isinstance(text, str) or len(text) > MAX_CODE:
            raise NotAnArticle("That code is too long to keep.")
        language = part.get("language")
        kept.update(text=text.replace("\r\n", "\n").replace("\r", "\n").strip("\n"),
                    language=language if isinstance(language, str) and re.fullmatch(r"[a-z0-9+#-]{1,20}", language) else "")
        return kept if kept["text"].strip() else None
    if kind == QUESTION:
        kept.update(question=line(part.get("question")), items=_items(part.get("items")))
        return kept if kept["question"] else None
    if kind in (BUTTON, SOURCE):
        kept.update(text=line(part.get("text")), link=inline.safe_link(part.get("link")))
        return kept if kept["text"] and (kept["link"] or kind == SOURCE) else None
    if kind == FILE:
        if part.get("file") not in files:
            raise NotAnArticle("A file in this article is missing.")
        return {**kept, "file": part["file"], "text": line(part.get("text")) or files[part["file"]]["title"]}
    raise NotAnArticle("Part of this article could not be read.")


def _named(value: Any, extension: str, fallback: str) -> str:
    name = re.sub(r"[^a-z0-9.-]+", "-", value.lower())[-100:].strip("-.") if isinstance(value, str) else ""
    return name or f"{fallback}.{extension}"


_PICTURE_TYPES = {"image/webp": "webp", "image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/avif": "avif", "image/svg+xml": "svg"}
_FILE_TYPES = {"application/pdf": "pdf"}


def checked_picture(key: str, picture: Any) -> Dict[str, Any]:
    """One picture. Without an address it is the place of one that could not be made, and ``asked`` says what belongs there."""
    if not isinstance(picture, Mapping) or not (web_address(picture.get("url")) or picture.get("url") == "" and line(picture.get("asked"))):
        raise NotAnArticle("A picture in this article has no address.")
    kind = picture.get("type") if picture.get("type") in _PICTURE_TYPES else ""
    return {"url": web_address(picture["url"]), "name": _named(picture.get("name"), _PICTURE_TYPES.get(kind, "webp"), key),
            "sha256": picture["sha256"] if re.fullmatch(r"[0-9a-f]{64}", str(picture.get("sha256") or "")) else "",
            "bytes": _whole(picture.get("bytes")), "type": kind, "width": _whole(picture.get("width")),
            "height": _whole(picture.get("height")), "alt": line(picture.get("alt")), "caption": line(picture.get("caption")),
            "asked": line(picture.get("asked"), longest=4_000)}


def checked_file(key: str, item: Any) -> Dict[str, Any]:
    if not isinstance(item, Mapping) or not web_address(item.get("url")):
        raise NotAnArticle("A file in this article has no address.")
    kind = item.get("type") if item.get("type") in _FILE_TYPES else ""
    return {"url": web_address(item["url"]), "name": _named(item.get("name"), _FILE_TYPES.get(kind, "pdf"), key),
            "sha256": item["sha256"] if re.fullmatch(r"[0-9a-f]{64}", str(item.get("sha256") or "")) else "",
            "bytes": _whole(item.get("bytes")), "type": kind, "title": line(item.get("title")) or "Download"}


def checked_author(author: Any, *, pictures: Mapping) -> Dict[str, str]:
    author = author if isinstance(author, Mapping) else {}
    return {"name": line(author.get("name"), longest=LONGEST["name"]), "role": line(author.get("role"), longest=LONGEST["role"]),
            "bio": line(author.get("bio"), longest=LONGEST["bio"]), "link": inline.safe_link(author.get("link")),
            "picture": author["picture"] if author.get("picture") in pictures else ""}


def topics_of(value: Any) -> List[str]:
    topics = (line(topic, longest=80) for topic in value[:20]) if isinstance(value, list) else ()
    return list(dict.fromkeys(topic for topic in topics if topic))


def web_name(value: Any, *, title: str = "") -> str:
    """The last piece of the article's address: small letters, digits and dashes."""
    for source in (value, title):
        plain = unicodedata.normalize("NFKD", source if isinstance(source, str) else "").encode("ascii", "ignore").decode()
        name = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:90].strip("-")
        if name:
            return name
    return "article"


def checked(document: Any) -> Dict[str, Any]:
    """A clean copy of an article, or ``NotAnArticle`` with a reason."""
    if not isinstance(document, Mapping) or document.get("format") != FORMAT:
        raise NotAnArticle("This article could not be read.")
    title = line(document.get("title"), longest=LONGEST["title"])
    if not title:
        raise NotAnArticle("An article needs a title.")
    pictures, files = document.get("pictures") or {}, document.get("files") or {}
    if not isinstance(pictures, Mapping) or not isinstance(files, Mapping) or len(pictures) > MAX_PICTURES or len(files) > MAX_PICTURES:
        raise NotAnArticle("This article has too many pictures or files.")
    if any(not isinstance(key, str) or not ID.fullmatch(key) for key in [*pictures, *files]):
        raise NotAnArticle("A picture in this article could not be read.")
    pictures = {key: checked_picture(key, value) for key, value in pictures.items()}
    files = {key: checked_file(key, value) for key, value in files.items()}
    parts = document.get("parts")
    if not isinstance(parts, list) or len(parts) > MAX_PARTS:
        raise NotAnArticle("This article has too many parts.")
    kept = [part for part in (checked_part(part, pictures=pictures, files=files) for part in parts) if part]
    if len({part["id"] for part in kept}) != len(kept):
        raise NotAnArticle("Part of this article could not be read.")
    main = document.get("main_picture") or ""
    if main and main not in pictures:
        raise NotAnArticle("The main picture is missing.")
    return {"format": FORMAT, "title": title, "description": line(document.get("description"), longest=LONGEST["description"]),
            "seo_title": line(document.get("seo_title"), longest=LONGEST["seo_title"]), "slug": web_name(document.get("slug"), title=title),
            "topics": topics_of(document.get("topics")), "author": checked_author(document.get("author"), pictures=pictures),
            "main_picture": main, "pictures": pictures, "files": files, "parts": kept, "notes": _notes(document.get("notes"))}


def _notes(notes: Any) -> List[Dict[str, str]]:
    """Notes stay when their part is taken out, so that an undo brings both back."""
    kept = []
    for note in notes[:100] if isinstance(notes, list) else []:
        if isinstance(note, Mapping) and isinstance(note.get("part"), str) and ID.fullmatch(note["part"]) and line(note.get("text")):
            kept.append({"part": note["part"], "text": line(note["text"]), "words": line(note.get("words"), longest=MAX_WORDS)})
    return kept


def position(document: Mapping, part_id: str) -> int:
    """Where a part is in the body, or -1."""
    return next((index for index, part in enumerate(document["parts"]) if part["id"] == part_id), -1)


def words_in(part: Mapping) -> Iterator[Tuple[str, str]]:
    """Every editable piece of text in a part, with the name used to change it."""
    kind = part["kind"]
    if kind in (TEXT, HEADING):
        yield "text", part["text"]
    elif kind in (BUTTON, SOURCE, FILE):
        yield "text", inline.from_plain(part["text"])
    elif kind == QUESTION:
        yield "question", inline.from_plain(part["question"])
    if kind in (LIST, QUOTE, QUESTION):
        for index, item in enumerate(part["items"]):
            yield f"items.{index}", item
    if kind == TABLE:
        for index, cell in enumerate(part["head"]):
            yield f"head.{index}", cell
        for row, cells in enumerate(part["rows"]):
            for index, cell in enumerate(cells):
                yield f"rows.{row}.{index}", cell


def signed(document: Mapping, name: str) -> Mapping:
    """The article with this name on it when nobody was chosen to be its author. Otherwise its page would say "By" and then
    nothing, with no place to write a name. A note that asks for a name is settled by writing another one.
    """
    if document["author"]["name"]:
        return document
    author = checked_author({**document["author"], "name": name}, pictures=document["pictures"])
    return {**document, "author": author, "notes": [
        {**note, "words": note["words"] or author["name"]} if note["part"] == "author" else note for note in document["notes"]]}


def shown_picture(document: Mapping, part_id: str) -> Mapping[str, Any]:
    """The picture that stands in a place now, or nothing."""
    index = position(document, part_id)
    key = document["main_picture"] if part_id == "main-picture" else document["parts"][index].get("picture") if index >= 0 else ""
    return document["pictures"].get(key, {})


def _claim_present(words: str, text: str) -> bool:
    """A change of punctuation, spacing or emphasis cannot clear a writer's evidence check."""
    if not words or words in text:
        return True
    def normalized(value):
        return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))
    claim = normalized(words)
    return bool(claim and f" {claim} " in f" {normalized(text)} ")


def current_notes(document: Mapping) -> List[Dict[str, str]]:
    """Notes from the writer, each only while the words it is about are still there, and one for each picture that is still missing."""
    texts = {part["id"]: " ".join(inline.words(text) for _, text in words_in(part)) for part in document["parts"]}
    texts.update({"title": document["title"], "description": document["description"], "main-picture": "", "author": document["author"]["name"]})
    places = ["main-picture", *(part["id"] for part in document["parts"] if part["kind"] == PICTURE)]
    return [*(note for note in document["notes"]
              if note["part"] in texts and _claim_present(note["words"], texts[note["part"]])),
            *({"part": place, "text": NO_PICTURE, "words": ""} for place in places if shown_picture(document, place).get("url") == "")]
