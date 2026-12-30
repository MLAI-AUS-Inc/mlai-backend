"""The page an article is read and edited on.

It is the article in the look of the founder's website, with a handle on every
piece of text. The handles exist only here, never in the website's own code.
``part_html`` is the one place that draws a part, for the first showing and
after every change, so what the founder sees is always what is stored.

The page is a document of its own with no access to the app around it. It holds
one script, ours, and talks to the app through messages. See ``page.js``, with
``pasting.js`` for what a founder pastes and ``menus.js`` for their menu.
"""
from __future__ import annotations

from base64 import b64encode
from functools import lru_cache
from html.parser import HTMLParser
import json
import math
from pathlib import Path
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Tuple

from . import inline, quick_answers
from .document import (BUTTON, CODE, FILE, HEADING, LIST, PICTURE, QUESTION, QUOTE, SOURCE, TABLE, TEXT, current_notes, position,
                       web_name, words_in)
from .look import Look, filled, plain

_HERE = Path(__file__).resolve().parent
# Stands where a picture is still missing, until the founder makes it or leaves it out.
_MISSING = "data:image/svg+xml;base64," + b64encode(
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630" width="1200" height="630">'
    b'<rect width="1200" height="630" fill="#8a8a85" fill-opacity=".2"/><g fill="none" stroke="#77776f" stroke-width="10" stroke-linejoin="round">'
    b'<rect x="495" y="185" width="210" height="160" rx="14"/><circle cx="555" cy="235" r="16"/><path d="M500 330l65-55 45 35 45-45 45 45"/></g>'
    b'<text x="600" y="430" text-anchor="middle" font-family="system-ui,sans-serif" font-size="46" font-weight="600" fill="#77776f">'
    b'No picture yet</text></svg>').decode()
_BODY, _BODY_END = "<!--mlai:body-->", "<!--mlai:body-end-->"
_CONTENTS, _CONTENTS_END = "<!--mlai:contents-->", "<!--mlai:contents-end-->"
_OPTIONAL = re.compile(r"<!--mlai:(?:if ([a-z-]+)|end)-->")
_MINUTES = re.compile(r"%%MLAI:(MINUTES-(\d{2,3}))%%")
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


def _source(picture: Mapping) -> str:
    return (picture["url"] or _MISSING) if picture else ""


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
        shown, caption = {"SRC": plain(_source(picture)), "ALT": plain(picture["alt"] or picture["caption"])}, plain(picture["caption"])
        if caption and "picture-captioned" in blocks:
            return block("picture-captioned", text=caption, at="caption", **shown)
        return block("picture", **shown) + (block("caption", text=caption, at="caption") if caption else "")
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


class _ReadingTags(HTMLParser):
    """Insert marks at actual opening tags, never at a tag-like string in an attribute or text."""

    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in ("table", "figure", "figcaption"):
            line, col = self.getpos()
            self.tags.append((tag, line - 1, col + len(tag) + 1))

    def marked(self, html, nodes, mark):
        if [tag for tag, _, _ in self.tags] != [n["tag"] for n in nodes]:
            return html
        lines = html.split("\n")
        for (_, row, at), node in reversed(list(zip(self.tags, nodes))):
            lines[row] = lines[row][:at] + mark(node) + lines[row][at:]
        return "\n".join(lines)


def body_html(document: Mapping, look: Look) -> str:
    drawn: List[str] = []
    sources: List[str] = []
    treatment = quick_answers.editor_state(document, look)
    members = {}
    for node in treatment.get("treatment", []):
        members.setdefault(node["id"], []).append(node)

    def mark(node):
        return _handle("mlai-qa", node["role"]) + _handle("mlai-variant", treatment["variant"])

    def rendered(part):
        html = part_html(part, document, look)
        nodes = members.get(part["id"])
        if not nodes:
            return html
        if nodes[0].get("tag") in ("figure", "table"):
            return _ReadingTags(html).marked(html, nodes, mark)
        marker = _handle("part", part["id"])
        pieces = html.split(marker)
        if len(pieces) != len(nodes) + 1:
            return html
        return pieces[0] + "".join(marker + mark(node) + after
                                   for node, after in zip(nodes, pieces[1:]))

    for part in [*document["parts"], None]:
        if part is not None and part["kind"] == SOURCE:
            sources.append(rendered(part))
            continue
        if sources:
            drawn.append(filled(look.blocks["ul"], {"INNER": "".join(sources)}))
            sources = []
        if part is not None:
            drawn.append(rendered(part))
    return "\n".join(drawn)


def _around(document: Mapping) -> Dict[str, str]:
    """The values around the body, as HTML."""
    pictures, author = document["pictures"], document["author"]
    main, face = pictures.get(document["main_picture"], {}), pictures.get(author["picture"], {})
    return {"TITLE": plain(document["title"]), "DESCRIPTION": plain(document["description"]), "AUTHOR-NAME": plain(author["name"]),
            "AUTHOR-ROLE": plain(author["role"]), "AUTHOR-BIO": plain(author["bio"]), "AUTHOR-PICTURE": plain(face.get("url", "")),
            "AUTHOR-INITIALS": plain("".join(word[0] for word in author["name"].split()[:2]).upper()),
            "MAIN-PICTURE": plain(_source(main)), "MAIN-PICTURE-ALT": plain(main.get("alt", "") or main.get("caption", "")),
            "TOPIC": plain(document["topics"][0] if document["topics"] else "")}


def _minutes(document: Mapping, look: Look) -> Dict[str, str]:
    """How long the article takes to read, at the pace the website counts with."""
    amount = sum(len(inline.words(text).split()) for part in document["parts"] for _, text in words_in(part))
    return {name: str(max(1, math.ceil(amount / int(pace)))) for name, pace in _MINUTES.findall(look.page) if int(pace)}


def _twice(text: str) -> str:
    """Words that meet the markers of the page once more after they were filled in."""
    return plain(text).replace("%%MLAI", "%&#37;MLAI")


def _contents(document: Mapping, template: str) -> str:
    """The website's own list of contents, with the headings of this article and the smaller ones under each."""
    headings: List[Tuple[str, List[str]]] = []
    for part in document["parts"]:
        if part["kind"] == HEADING and part["level"] == 2:
            headings.append((inline.words(part["text"]), []))
        elif headings and (part["kind"] == QUESTION or (part["kind"] == HEADING and part["level"] == 3)):
            headings[-1][1].append(part["question"] if part["kind"] == QUESTION else inline.words(part["text"]))

    def entry(inside: str, text: str, number: int) -> str:
        return filled(inside, {"ANCHOR": web_name(text), "WORDS": _twice(text), "COUNT": str(number)})

    def one(text: str, number: int, under: List[str]) -> str:
        def smaller(name: str, inside: str) -> str:
            if name == "contents-small":
                return "".join(entry(inside, each, count) for count, each in enumerate(under, 1))
            return inside if under else ""
        return entry(_optional(template, smaller), text, number)

    return _CONTENTS + "".join(one(text, number, under) for number, (text, under) in enumerate(headings, 1)) + _CONTENTS_END


def _topics(topics: List[str], template: str) -> str:
    """One entry for each topic, with what this website puts between two of them."""
    last = len(topics) - 1
    return "".join(filled(_optional(template, lambda _, between: between if number < last else ""), {"TOPIC": _twice(topic)})
                   for number, topic in enumerate(topics))


def _optional(template: str, drawn: Callable[[str, str], str]) -> str:
    """The template with ``drawn(name, inside)`` in place of every optional part, the inner ones first."""
    pieces = _OPTIONAL.split(template)
    names: List[str] = []
    texts = [pieces[0]]
    for name, text in zip(pieces[1::2], pieces[2::2]):
        if name:
            names.append(name)
            texts.append(text)
        elif names:
            inside = texts.pop()
            texts[-1] += drawn(names.pop(), inside) + text
        else:
            texts[-1] += text
    return "".join(texts)


def _drawn(document: Mapping, look: Look) -> Tuple[str, List[str]]:
    """What stands around the body, and each list of contents in it."""
    author, contents = document["author"], []
    shown = {"main-picture": document["main_picture"], "author-role": author["role"], "author-bio": author["bio"],
             "author-picture": author["picture"], "description": document["description"], "topic": document["topics"]}

    def optional(name: str, inside: str) -> str:
        if name.startswith(("contents-", "topics-")):
            return f"<!--mlai:if {name}-->{inside}<!--mlai:end-->"  # Drawn with the heading above it, or between two topics.
        if name == "topics":
            return _topics(document["topics"], inside)
        if name == "contents":
            contents.append(_contents(document, inside))
            return contents[-1]
        if name == "author":
            return inside  # An emptied name keeps its place, so that another one can be written there.
        if name == "main-picture" and not shown[name]:
            return f'<template data-mlai-spare="main-picture">{inside}</template>'  # Its place, for when a founder adds one.
        return inside if shown.get(name) else ""

    return _optional(look.page, optional), contents


def _shell(document: Mapping, look: Look) -> str:
    return filled(_drawn(document, look)[0], {**_around(document), **_minutes(document, look), "BODY": _BODY + body_html(document, look) + _BODY_END})


@lru_cache(maxsize=None)
def _ours(name: str) -> str:
    return (_HERE / name).read_text(encoding="utf-8")


def _data(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).replace("<", "\\u003c")


def fresh_parts(document: Mapping, look: Look) -> Dict[str, str]:
    """An empty part of each kind the founder can add, for the page to copy."""
    empty = {"text": {"kind": TEXT, "text": ""}, "heading": {"kind": HEADING, "level": 2, "text": ""},
             "heading-3": {"kind": HEADING, "level": 3, "text": ""}, "heading-4": {"kind": HEADING, "level": 4, "text": ""},
             "list": {"kind": LIST, "ordered": False, "items": [""]}, "numbered": {"kind": LIST, "ordered": True, "items": [""]},
             "quote": {"kind": QUOTE, "items": [""]}, "question": {"kind": QUESTION, "question": "", "items": [""]},
             "table": {"kind": TABLE, "head": ["", ""], "rows": [["", ""], ["", ""]]}}
    return {name: part_html({"id": FRESH, **part}, document, look) for name, part in empty.items()}


def page(document: Mapping, *, look: Look, state: Mapping, nonce: str) -> str:
    """The whole page. ``state`` is what the script starts from."""
    start = {**state, "look": look.name, "notes": current_notes(document), "fresh": fresh_parts(document, look), "details": details(document),
             "around": around(document)}
    ours = (f'<style id="mlai-style" nonce="{nonce}">{_ours("page.css")}</style>'
            f'<script type="application/json" id="mlai-start" nonce="{nonce}">{_data(start)}</script>'
            f'<script nonce="{nonce}">{_ours("menus.js")}{_ours("pasting.js")}{_ours("page.js")}</script>')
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


def _described(document: Mapping, key: str) -> Dict[str, Any]:
    picture = document["pictures"][key]
    return {"alt": picture["alt"], "caption": picture["caption"], "asked": picture["asked"], "made": bool(picture["url"])}


def redrawn(document: Mapping, look: Look) -> Dict[str, Any]:
    """The same page in another look, for one that is open. Its script goes on, and puts this in the place of what it shows."""
    return {"look": look.name, "page": _shell(document, look), "fresh": fresh_parts(document, look)}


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
    result = {**state, "look": look.name, "details": details(document), "notes": current_notes(document), "around": around(document)}
    if look.of_website and "<!--mlai:if contents-->" in look.page:
        result["contents"] = _drawn(document, look)[1]
    if whole:
        return {**result, "body": body_html(document, look), "changed": sorted(name for name in touched if ":" not in name)}
    return {**result, "parts": changed_parts(document, touched, look)}


def around(document: Mapping) -> Dict[str, str]:
    """Plain values of what stands around the body, for the page to show after a change."""
    pictures, author = document["pictures"], document["author"]
    main = pictures.get(document["main_picture"], {})
    return {"title": document["title"], "description": document["description"], "author.name": author["name"],
            "author.role": author["role"], "author.bio": author["bio"], "main-picture.url": _source(main),
            "main-picture.alt": main.get("alt", "") or main.get("caption", "")}
