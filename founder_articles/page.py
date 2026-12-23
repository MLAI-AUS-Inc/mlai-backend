"""The page an article is read and edited on.

It is the article in the look of the founder's website, with a handle on every
piece of text. The handles exist only here, never in the website's own code.
``part_html`` is the one place that draws a part, for the first showing and
after every change, so what the founder sees is always what is stored.

The page is a document of its own with no access to the app around it. It holds
one script, ours, and talks to the app through messages. See ``page.js``.
"""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Mapping

from . import inline
from .document import (BUTTON, CODE, FILE, HEADING, LIST, PICTURE, QUESTION, QUOTE, SOURCE, TABLE, TEXT, current_notes, position,
                       web_name)
from .look import Look, filled, plain

_HERE = Path(__file__).resolve().parent
_BODY, _BODY_END = "<!--mlai:body-->", "<!--mlai:body-end-->"
_OPTIONAL = re.compile(r"<!--mlai:if ([a-z-]+)-->(.*?)<!--mlai:end-->", re.S)
_INLINE = re.compile(r'<(strong|em|code)>|</(strong|em|code)>|<a href="([^"]*)">|(</a>)')
FRESH = "p-new"


def _handle(name: str, value: str) -> str:
    return f' data-{name}="{value}"'


def words_html(markdown: str, look: Look) -> str:
    """Words with the website's own bold, links and code."""
    html = inline.to_html(markdown)
    if not look.of_website or "<" not in html:
        return html

    def swap(found: "re.Match[str]") -> str:
        opened, closed, link, link_end = found.groups()
        name = "a" if link is not None or link_end else (opened or closed).replace("code", "mono")
        before, after = look.blocks[name].split("%%MLAI:WORDS%%")
        return before.replace("%%MLAI:HREF%%", link or "") if opened or link is not None else after

    return _INLINE.sub(swap, html)


def _link(part: Mapping, address: str, look: Look) -> str:
    """A link that is one part: its words are edited, its address is changed beside them."""
    text = plain(part["text"])
    if not address:
        return text
    drawn = filled(look.blocks["a"], {"HREF": plain(address), "WORDS": text})
    return drawn.replace("<a ", f'<a{_handle("at", "text")} ', 1)


def part_html(part: Mapping, document: Mapping, look: Look) -> str:
    """One part as the reader sees it. Every outer tag carries the part's name, every text its place in the part."""
    kind, blocks = part["kind"], look.blocks
    own = _handle("part", part["id"]) + _handle("kind", kind)

    def block(name: str, *, text: str = "", at: str = "", outer: bool = True, **values: str) -> str:
        return filled(blocks[name], {"PART": own if outer else "", "AT": _handle("at", at) if at else "", "WORDS": text, **values})

    def item(name: str, index: int, text: str, *, outer: bool = False) -> str:
        return block(name, text=words_html(text, look), at=f"items.{index}", outer=outer)

    if kind == TEXT:
        return block("p", text=words_html(part["text"], look), at="text")
    if kind == HEADING:
        anchor = web_name(inline.words(part["text"]))
        return block(f"h{part['level']}", text=words_html(part["text"], look), at="text", ID=f' id="{anchor}"', ANCHOR=anchor)
    if kind == LIST:
        return block("ol" if part["ordered"] else "ul", INNER="".join(item("li", index, text) for index, text in enumerate(part["items"])))
    if kind == QUOTE:
        return block("quote", INNER="".join(item("quote-p", index, text) for index, text in enumerate(part["items"])))
    if kind == TABLE:
        def cells(name: str, row: Iterable[str], place: str) -> str:
            drawn = "".join(block(name, text=words_html(cell, look), at=f"{place}.{index}", outer=False) for index, cell in enumerate(row))
            return filled(blocks["tr"], {"INNER": drawn})
        return block("table", HEAD=cells("th", part["head"], "head"),
                     ROWS="".join(cells("td", row, f"rows.{number}") for number, row in enumerate(part["rows"])))
    if kind == PICTURE:
        picture = document["pictures"][part["picture"]]
        drawn = block("picture", SRC=plain(picture["url"]), ALT=plain(picture["alt"] or picture["caption"]))
        return drawn + (block("caption", text=plain(picture["caption"]), at="caption") if picture["caption"] else "")
    if kind == CODE:
        return block("code", text=plain(part["text"]), at="text")
    if kind == QUESTION:
        anchor = web_name(part["question"])
        return block("h3", text=plain(part["question"]), at="question", ID=f' id="{anchor}"', ANCHOR=anchor) + "".join(
            item("p", index, text, outer=True) for index, text in enumerate(part["items"]))
    if kind == BUTTON:
        return block("p", text=_link(part, part["link"], look))
    if kind == FILE:
        return block("p", text=_link(part, document["files"][part["file"]]["url"], look))
    if kind == SOURCE:
        return block("li", text=_link(part, part["link"], look), at="" if part["link"] else "text")
    raise ValueError(f"No page for {kind}")


def body_html(document: Mapping, look: Look) -> str:
    drawn: List[str] = []
    sources: List[str] = []
    for part in [*document["parts"], None]:
        if part is not None and part["kind"] == SOURCE:
            sources.append(part_html(part, document, look))
            continue
        if sources:
            drawn.append(filled(look.blocks["ul"], {"INNER": "".join(sources)}))
            sources = []
        if part is not None:
            drawn.append(part_html(part, document, look))
    return "\n".join(drawn)


def _around(document: Mapping) -> Dict[str, str]:
    """The values around the body, as HTML."""
    pictures, author = document["pictures"], document["author"]
    main, face = pictures.get(document["main_picture"], {}), pictures.get(author["picture"], {})
    amount = sum(len(inline.words(text).split()) for part in document["parts"] for text in _texts(part))
    return {"TITLE": plain(document["title"]), "DESCRIPTION": plain(document["description"]), "AUTHOR-NAME": plain(author["name"]),
            "AUTHOR-ROLE": plain(author["role"]), "AUTHOR-BIO": plain(author["bio"]), "AUTHOR-PICTURE": plain(face.get("url", "")),
            "MAIN-PICTURE": plain(main.get("url", "")), "MAIN-PICTURE-ALT": plain(main.get("alt", "") or main.get("caption", "")),
            "MINUTES": str(max(1, round(amount / 220))), "TOPIC": plain(document["topics"][0] if document["topics"] else "")}


def _texts(part: Mapping) -> List[str]:
    return [*part.get("items", []), *([part["text"]] if part["kind"] in (TEXT, HEADING) else [])]


def _contents(document: Mapping, template: str) -> str:
    """The website's own list of contents, with the headings of this article."""
    return "".join(filled(template, {"ANCHOR": web_name(inline.words(part["text"])), "WORDS": plain(inline.words(part["text"]))})
                   for part in document["parts"] if part["kind"] == HEADING and part["level"] == 2)


def _shell(document: Mapping, look: Look) -> str:
    around = _around(document)
    shown = {"main-picture": bool(document["main_picture"]), "author": bool(document["author"]["name"]),
             "author-role": bool(document["author"]["role"]), "author-bio": bool(document["author"]["bio"]),
             "author-picture": bool(document["author"]["picture"]), "description": bool(document["description"]),
             "topic": bool(document["topics"])}

    def optional(found: "re.Match[str]") -> str:
        name, inside = found.groups()
        if name == "contents":
            return _contents(document, inside)
        if name == "main-picture" and not shown[name]:
            return f'<template data-mlai-spare="main-picture">{inside}</template>'  # Its place, for when a founder adds one.
        return inside if shown.get(name) else ""

    page = _OPTIONAL.sub(optional, look.page)
    return filled(page, {**around, "BODY": _BODY + body_html(document, look) + _BODY_END})


@lru_cache(maxsize=None)
def _ours(name: str) -> str:
    return (_HERE / name).read_text(encoding="utf-8")


def _data(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).replace("<", "\\u003c")


def fresh_parts(document: Mapping, look: Look) -> Dict[str, str]:
    """An empty part of each kind the founder can add, for the page to copy."""
    empty = {"text": {"kind": TEXT, "text": ""}, "heading": {"kind": HEADING, "level": 2, "text": ""},
             "list": {"kind": LIST, "ordered": False, "items": [""]}, "quote": {"kind": QUOTE, "items": [""]},
             "question": {"kind": QUESTION, "question": "", "items": [""]}}
    return {name: part_html({"id": FRESH, **part}, document, look) for name, part in empty.items()}


def page(document: Mapping, *, look: Look, state: Mapping, nonce: str) -> str:
    """The whole page. ``state`` is what the script starts from."""
    start = {**state, "notes": current_notes(document), "fresh": fresh_parts(document, look), "details": details(document)}
    ours = (f'<style nonce="{nonce}">{_ours("page.css")}</style>'
            f'<script type="application/json" id="mlai-start" nonce="{nonce}">{_data(start)}</script>'
            f'<script nonce="{nonce}">{_ours("page.js")}</script>')
    shell = _shell(document, look)
    end = shell.lower().rfind("</body>")
    return shell[:end] + ours + shell[end:] if end >= 0 else shell + ours


def rules(nonce: str, *, ancestors: str) -> str:
    """What the page may do: run our script, show pictures and fonts, and nothing else."""
    return ("default-src 'none'; "
            f"script-src 'nonce-{nonce}'; style-src 'unsafe-inline' https: data:; img-src https: data: blob:; font-src https: data:; "
            "media-src https: data:; connect-src 'none'; frame-src 'none'; object-src 'none'; form-action 'none'; base-uri 'none'; "
            f"frame-ancestors {ancestors}; sandbox allow-scripts")


def details(document: Mapping) -> Dict[str, Any]:
    """What is edited beside the page: links, descriptions of pictures, and the words for search engines."""
    links = {part["id"]: part["link"] for part in document["parts"] if part["kind"] in (BUTTON, SOURCE)}
    pictures = {part["id"]: _described(document, part["picture"]) for part in document["parts"] if part["kind"] == PICTURE}
    if document["main_picture"]:
        pictures["main-picture"] = _described(document, document["main_picture"])
    return {"links": links, "pictures": pictures}


def _described(document: Mapping, key: str) -> Dict[str, str]:
    picture = document["pictures"][key]
    return {"alt": picture["alt"], "caption": picture["caption"], "asked": picture["asked"]}


def changed_parts(document: Mapping, touched: Iterable[str], look: Look) -> Dict[str, Any]:
    """The parts a change touched, drawn again. ``None`` stands for a part that is gone."""
    result: Dict[str, Any] = {}
    showing = {name.split(":", 1)[1] for name in touched if name.startswith("picture:")}
    wanted = {name for name in touched if ":" not in name}
    wanted |= {part["id"] for part in document["parts"] if part["kind"] == PICTURE and part["picture"] in showing}
    for part_id in wanted:
        index = position(document, part_id)
        result[part_id] = part_html(document["parts"][index], document, look) if index >= 0 else None
    return result


def answer(document: Mapping, *, state: Mapping, look: Look, touched: Iterable[str] = (), whole: bool = False) -> Dict[str, Any]:
    """What the page needs after a change: the parts that changed, or the whole body."""
    touched = set(touched)
    result = {**state, "details": details(document), "notes": current_notes(document), "around": around(document)}
    if whole:
        return {**result, "body": body_html(document, look), "changed": sorted(name for name in touched if ":" not in name)}
    return {**result, "parts": changed_parts(document, touched, look)}


def around(document: Mapping) -> Dict[str, str]:
    """Plain values of what stands around the body, for the page to show after a change."""
    pictures, author = document["pictures"], document["author"]
    main = pictures.get(document["main_picture"], {})
    return {"title": document["title"], "description": document["description"], "author.name": author["name"],
            "author.role": author["role"], "author.bio": author["bio"], "main-picture.url": main.get("url", ""),
            "main-picture.alt": main.get("alt", "") or main.get("caption", "")}
