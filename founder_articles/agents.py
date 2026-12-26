"""A saved article for the AI agent that a founder connected, in the terms the agent tools already use.

The agent reads the whole article as Markdown and changes it text by text. Its changes go in by the same door as the
founder's own: each is kept and can be undone, and none goes over words that changed after the agent read them.
An agent can't publish. That stays one press of the founder.
"""
from __future__ import annotations

from hashlib import sha256
from html import escape
import json
import re
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence

from . import edits, inline, publishing, store, website
from .document import BUTTON, CODE, FILE, HEADING, LIST, NotAnArticle, PICTURE, QUESTION, QUOTE, SOURCE, TEXT
from .models import Article
from .package import as_text

HOW_TO_PUBLISH = "The founder publishes this article with one press in MLAI Chat. An agent can't do that for them."
READ_AGAIN = "This article changed since you read it. Read it again before you save."
_LABELS = {TEXT: "Paragraph", HEADING: "Heading", LIST: "List item", QUOTE: "Quote", QUESTION: "Answer", CODE: "Code",
           BUTTON: "Button", SOURCE: "Source", FILE: "File"}


class NotSaved(Exception):
    """Nothing was changed. The words say why, for the agent and its founder."""


class _Text(NamedTuple):
    """One text of an article. A plain one can't hold bold, links and the like."""

    part: str
    at: str
    label: str
    value: str
    plain: bool = False

    @property
    def id(self) -> str:
        return self.part if self.at == "text" else f"{self.part}.{self.at}"


def _picture(part: str, picture: Optional[Mapping]) -> Iterator[_Text]:
    if picture and picture["url"]:
        yield _Text(part, "alt", "Picture description", picture["alt"], True)
        yield _Text(part, "caption", "Picture caption", picture["caption"], True)


def _texts(document: Mapping) -> Iterator[_Text]:
    """Every text that can be changed, from the top of the article to the bottom."""
    yield _Text("title", "text", "Title", document["title"], True)
    yield _Text("description", "text", "Description", document["description"], True)
    yield from _picture("main-picture", document["pictures"].get(document["main_picture"]))
    for part in document["parts"]:
        key, kind, label = part["id"], part["kind"], _LABELS.get(part["kind"], "")
        if kind == PICTURE:
            yield from _picture(key, document["pictures"][part["picture"]])
        if kind == QUESTION:
            yield _Text(key, "question", "Question", part["question"], True)
        if "text" in part:
            yield _Text(key, "text", label, part["text"], kind not in (TEXT, HEADING))
        for number, item in enumerate(part.get("items", ())):
            yield _Text(key, f"items.{number}", label, item)
        for number, cell in enumerate(part.get("head", ())):
            yield _Text(key, f"head.{number}", "Table heading", cell)
        for row, cells in enumerate(part.get("rows", ())):
            for number, cell in enumerate(cells):
                yield _Text(key, f"rows.{row}.{number}", "Table cell", cell)


def draft(article: Article, run_id: str) -> Dict[str, Any]:
    """The article as an agent reads it."""
    document, revision = article.document, str(article.number)
    pictures = publishing.package_of(article)["pictures"]
    return {
        "revision": revision, "previewPending": False, "latestRunId": None,
        "fields": [{"id": text.id, "kind": "text", "label": text.label, "value": text.value, "required": text.id == "title"}
                   for text in _texts(document)],
        "articleExport": {"version": 1, "status": "ready", "runId": run_id, "revision": revision, "format": "markdown",
                          "markdown": as_text(document)["text"],
                          "metadata": {name: document[name] for name in ("title", "slug", "description")},
                          "media": [{name: picture[name] for name in ("url", "alt", "caption")} for picture in pictures]}}


def _commands(text: _Text, value: str, *, paragraph: bool) -> List[Dict[str, Any]]:
    if paragraph:
        return edits.in_paragraphs(text.part, [piece for piece in re.split(r"\n[ \t]*\n", value) if piece.strip()] or [""])
    return [{"do": "words", "part": text.part, "at": text.at, "html": escape(value) if text.plain else inline.to_html(value)}]


def revise(article: Article, changes: Sequence[Mapping[str, str]], *, key: str, user) -> str:
    """Save an agent's changes, all or none, and say which revision the article has now.

    ``key`` is the agent's own name for the request. The same request sent twice goes in once.
    """
    press = sha256(json.dumps([key, list(changes)], sort_keys=True).encode()).hexdigest()
    if article.edits.filter(press=press).exists():
        return str(article.number)
    texts = list(_texts(article.document))
    now, wanted = {text.id: text.value for text in texts}, {change["fieldId"]: change for change in changes}
    if len(wanted) < len(changes):
        raise NotSaved("Send one change for each text.")
    if any(name not in now or now[name] != change["originalValue"] for name, change in wanted.items()):
        raise NotSaved(READ_AGAIN)
    kinds = {part["id"]: part["kind"] for part in article.document["parts"]}
    # From the bottom up: a line that is emptied goes away, and the lines below it move up.
    commands = [command for text in reversed(texts) if text.id in wanted
                for command in _commands(text, wanted[text.id]["value"], paragraph=kinds.get(text.part) == TEXT)]
    try:
        return str(store.edit(article.pk, commands, number=article.number, press=press, user=user).article.number)
    except (store.ChangedElsewhere, edits.NoSuchPart) as exc:
        raise NotSaved(READ_AGAIN) from exc
    except NotAnArticle as exc:
        raise NotSaved(str(exc)) from exc


def abilities(found: Mapping) -> Dict[str, Any]:
    """What an agent can do for a startup that writes here. The state of a website can't hold an article up."""
    writes = bool(found.get("canGeneratePortableDraft"))
    return {**found, **({"stage": "ready", "reasonCode": "", "reason": ""} if writes else {}), "canGenerateArticle": writes,
            "canPublishArticle": False, "publishingReasonCode": "founder_publishes", "publishingReason": HOW_TO_PUBLISH}


def is_private(article: Article) -> bool:
    """Whether this article is only here: nobody has published it yet, or it didn't stay on the website."""
    return _is_private(website.progress_of(article))


def _is_private(progress: Optional[Mapping]) -> bool:
    return progress is None or progress["state"] == "not_there"


def listed(organization, *, limit: int, private_only: bool = False) -> List[Dict[str, Any]]:
    """The articles of a startup for an agent, newest first, and where each stands on the website."""
    found: List[Dict[str, Any]] = []
    for article in publishing.of(organization).filter(run__isnull=False).select_related("run", "organization").defer(None):
        progress = website.progress_of(article)
        if not private_only or _is_private(progress):
            found.append({"runId": article.run.run_id, "title": article.document["title"], "status": "completed",
                          "updatedAt": article.updated_at.isoformat(), "publishing": progress})
        if len(found) >= limit:
            break
    return found
