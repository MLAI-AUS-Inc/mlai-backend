"""The article as other parts of MLAI receive it.

``package`` makes the hand-over agreed between the article and the website
adapter: the whole body as Markdown and as HTML, every picture and file it
uses, and its questions, button and sources once more as fields. The HTML is
made from the Markdown and from nothing else, so the two can never differ.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import re
from typing import Any, Dict, List, Mapping

from markdown_it import MarkdownIt

from . import inline, quick_answers
from .document import BUTTON, CODE, FILE, HEADING, LIST, PICTURE, QUESTION, QUOTE, SOURCE, TABLE, TEXT

PACKAGE = "mlai-article-2"
_PICTURE_FIELDS = ("url", "name", "sha256", "bytes", "type", "width", "height", "alt", "caption")


def _picture_tag(renderer, tokens, index, options, env):
    # The library leaves escaped characters out of a picture's description.
    token = tokens[index]
    token.attrs["alt"] = "".join(" " if child.type in ("softbreak", "hardbreak") else child.content for child in token.children or [])
    return renderer.renderToken(tokens, index, options, env)


@lru_cache(maxsize=1)
def _markdown():
    reader = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable("table")
    reader.add_render_rule("image", _picture_tag)
    return reader


def _cell(text: str) -> str:
    # A bar left over here is inside code, where only this spelling is read as a bar.
    return text.replace("  \n", " ").replace("|", "\\|")


def _heading(level: int, text: str) -> str:
    return "#" * level + " " + re.sub(r"(#+)$", lambda match: "\\" + match.group(), text)


def _picture(picture: Mapping) -> str:
    if not picture["url"]:
        return ""  # It could not be made. Nobody but its founder sees that place.
    alt = inline.from_plain(picture["alt"] or picture["caption"]).replace("\n", " ")
    written = f"![{alt}]({inline.safe_link(picture['url'])})"
    caption = inline.from_plain(picture["caption"])
    return f"{written}\n\n*{caption}*" if caption else written


def part_markdown(part: Mapping, document: Mapping) -> str:
    """One part of the body as Markdown."""
    kind = part["kind"]
    if kind == TEXT:
        return part["text"]
    if kind == HEADING:
        return _heading(part["level"], part["text"])
    if kind == LIST:
        lines = []
        for number, item in enumerate(part["items"], 1):
            sign = f"{number}. " if part["ordered"] else "- "
            lines.append(sign + item.replace("\n", "\n" + " " * len(sign)))
        return "\n".join(lines)
    if kind == QUOTE:
        return "\n>\n".join("> " + item.replace("\n", "\n> ") for item in part["items"])
    if kind == TABLE:
        rows = [part["head"], ["---"] * len(part["head"]), *part["rows"]]
        return "\n".join("| " + " | ".join(_cell(cell) for cell in row) + " |" for row in rows)
    if kind == PICTURE:
        return _picture(document["pictures"][part["picture"]])
    if kind == CODE:
        fence = "`" * max(3, max((len(run) for run in re.findall(r"`+", part["text"])), default=0) + 1)
        return f"{fence}{part['language']}\n{part['text']}\n{fence}"
    if kind == QUESTION:
        return "\n\n".join([_heading(3, inline.from_plain(part["question"])), *part["items"]])
    if kind == BUTTON:
        return f"[{inline.from_plain(part['text'])}]({part['link']})"
    if kind == SOURCE:
        text = inline.from_plain(part["text"])
        return f"- [{text}]({part['link']})" if part["link"] else f"- {text}"
    if kind == FILE:
        return f"[{inline.from_plain(part['text'])}]({document['files'][part['file']]['url']})"
    raise ValueError(f"No Markdown for {kind}")


def body_markdown(document: Mapping) -> str:
    """The whole body, without the title, the description and the main picture."""
    return written_parts(document, ranges=False)[0]


def written_parts(document: Mapping, *, ranges: bool = True):
    """Canonical emitter and exact half-open character ranges, before asset substitution."""
    spans, offset = {}, 0
    written: List[str] = []
    before = ""
    for part in document["parts"]:
        text = part_markdown(part, document)
        if not text:
            continue
        # Sources in a row are one list.
        joined = "\n" if part["kind"] == before == SOURCE else "\n\n"
        separator = joined if written else ""
        if ranges:
            start = offset + len(separator)
            offset = start + len(text)
            spans[part["id"]] = (start, offset)
        written.extend([separator, text])
        before = part["kind"]
    return "".join(written) + ("\n" if written else ""), spans


def body_html(markdown: str) -> str:
    """The one function that turns an article's Markdown into HTML."""
    return _markdown().render(markdown)


def as_text(document: Mapping) -> Dict[str, str]:
    """The article to paste somewhere else: formatted, and as Markdown for places that only take plain text."""
    main = document["main_picture"]
    top = [_heading(1, inline.from_plain(document["title"])), _picture(document["pictures"][main]) if main else ""]
    text = "\n\n".join(piece for piece in [*top, body_markdown(document)] if piece)
    return {"html": body_html(text), "text": text}


def _answer(items: List[str]) -> str:
    return "\n\n".join(inline.words(item) for item in items)


def _content(document: Mapping) -> Dict[str, Any]:
    markdown = body_markdown(document)
    pictures = document["pictures"]
    shown = [document["main_picture"], *(part["picture"] for part in document["parts"] if part["kind"] == PICTURE),
             document["author"]["picture"]]
    files = [part["file"] for part in document["parts"] if part["kind"] == FILE]
    # A website has one place for a closing button, so the last one counts.
    button = next((part for part in reversed(document["parts"]) if part["kind"] == BUTTON), None)

    def address(key: str) -> str:
        return pictures[key]["url"] if key else ""

    return {
        "slug": document["slug"], "title": document["title"], "seo_title": document["seo_title"] or document["title"],
        "description": document["description"], "topics": list(document["topics"]),
        "author": {**document["author"], "picture": address(document["author"]["picture"])},
        "main_picture": address(document["main_picture"]), "body_markdown": markdown, "body_html": body_html(markdown),
        "pictures": [{field: pictures[key][field] for field in _PICTURE_FIELDS} for key in dict.fromkeys(shown) if address(key)],
        "files": [dict(document["files"][key]) for key in dict.fromkeys(files)],
        "questions": [{"question": part["question"], "answer": _answer(part["items"])}
                      for part in document["parts"] if part["kind"] == QUESTION],
        "button": {"text": button["text"], "link": button["link"]} if button else {"text": "", "link": ""},
        "sources": [{"title": part["text"], "link": part["link"]} for part in document["parts"] if part["kind"] == SOURCE],
    }


def version_of(document: Mapping) -> str:
    """The same words, pictures and details always have the same version, also after an undo."""
    if quick_answers.KEY in document:
        return package(document, article_id="")["version"]
    return hashlib.sha256(json.dumps(_content(document), sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def package(document: Mapping, *, article_id: str) -> Dict[str, Any]:
    """The finished article for the website adapter. It sets ``date`` and ``updated`` itself."""
    content = _content(document)
    version = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return {"format": PACKAGE, "article_id": str(article_id), "version": version, "date": "", "updated": "", **content,
            **quick_answers.present(document, content, version)}
