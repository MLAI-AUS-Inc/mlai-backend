"""Changes a founder asks for in words: one part written again, or a new picture.

They are made in Content Factory and take from a few seconds to two minutes.
The article stays open for editing meanwhile. What is being made is noted on
the article, so the founder may leave, and any later look brings the result in.
"""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any, Dict, List, Mapping, Optional

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import inline, package, store, writer
from .document import HEADING, LIST, PICTURE, QUESTION, QUOTE, TEXT, NotAnArticle, new_id, position
from .models import Article, ArticleEdit

logger = logging.getLogger(__name__)
REWRITE, NEW_PICTURE = "rewrite", "picture"
LONGEST = timedelta(minutes=15)
SORRY = {REWRITE: "That change could not be made. Your words are as they were. Please try again.",
         NEW_PICTURE: "The new picture could not be made. The old one is still there, and any points were returned."}


class NotPossible(Exception):
    """The change can't be started. The words can be shown to a founder."""

    def __init__(self, words: str, status: int = 409):
        super().__init__(words)
        self.status = status


def picture_cost(organization) -> Optional[int]:
    from content_factory.article_review_billing import image_regeneration_cost

    return image_regeneration_cost(organization.domain)


def picture_price(organization) -> str:
    cost = picture_cost(organization)
    return f"This uses {cost} Roo Point{'' if cost == 1 else 's'}." if cost else ""


def _charge(article: Article, *, user, job: str, cost: int) -> None:
    from roo.permissions import InsufficientBalanceError
    from roo.services import PointsService

    try:
        PointsService.spend(user=user, delta=cost, source="CONTENT_FACTORY", description="New picture for an article",
                            created_by_slack_id="", idempotency_key=f"founder-article:{job}:charge",
                            reference_type="CONTENT_FACTORY_IMAGE", reference_id=job)
    except InsufficientBalanceError as exc:
        raise NotPossible(f"A new picture uses {cost} Roo Points, and you have fewer than that.", 402) from exc


def _give_back(about: Mapping) -> None:
    from roo.models import Ledger
    from roo.services import PointsService

    payer = _asked_by(about) if about.get("cost") else None
    if payer is not None and Ledger.objects.filter(user=payer, idempotency_key=f"founder-article:{about['job']}:charge").exists():
        PointsService.refund(user=payer, delta=about["cost"], source="CONTENT_FACTORY", description="A picture for an article could not be made",
                             created_by_slack_id="", idempotency_key=f"founder-article:{about['job']}:refund",
                             original_spend_key=f"founder-article:{about['job']}:charge",
                             reference_type="CONTENT_FACTORY_IMAGE", reference_id=about["job"])


def _request(article: Article, part_id: str, about: Mapping) -> Dict[str, Any]:
    """Everything the writer needs. It reads nothing about the website."""
    document, index = article.document, position(article.document, part_id)
    request = {"job": about["job"], "kind": about["kind"], "run_id": article.run.run_id if article.run_id else "",
               "domain": article.organization.domain, "title": document["title"], "description": document["description"],
               "words": about["words"]}
    if about["kind"] == NEW_PICTURE:
        key = document["main_picture"] if part_id == "main-picture" else document["parts"][index]["picture"]
        picture = document["pictures"][key]
        return {**request, "place": "main" if part_id == "main-picture" else "body",
                "picture": {name: picture[name] for name in ("asked", "alt", "caption", "width", "height")}}
    near = [package.part_markdown(part, document) for part in document["parts"][max(0, index - 3):index + 3] if part["id"] != part_id]
    return {**request, "part": {key: value for key, value in document["parts"][index].items() if key != "id"}, "near": near}


def start(article: Article, part_id: str, kind: str, words: str, *, press: str, user) -> None:
    index = position(article.document, part_id)
    part = article.document["parts"][index] if index >= 0 else None
    if kind == NEW_PICTURE:
        if not (part and part["kind"] == PICTURE) and not (part_id == "main-picture" and article.document["main_picture"]):
            raise NotPossible("That picture is no longer in the article.")
        cost = picture_cost(article.organization)
        if cost is None:
            raise NotPossible("New pictures can't be made right now.")
    else:
        if part is None or part["kind"] not in (TEXT, HEADING, LIST, QUOTE, QUESTION):
            raise NotPossible("That part is no longer in the article." if part is None else "That part can't be rewritten.")
        if not words:
            raise NotPossible("Say what should change.", 400)
        cost = 0
    about = {"kind": kind, "job": press, "words": words[:2_000], "at": timezone.now().isoformat(), "user": user.pk, "cost": cost}
    if not store.start_work(article.pk, part_id, about):
        raise NotPossible("A change is already being made here.")
    try:
        if cost:
            _charge(article, user=user, job=press, cost=cost)
    except NotPossible:
        store.end_work(article.pk, part_id, press)
        raise
    answer = writer.ask(_request(article, part_id, about))
    if 400 <= answer.status < 500 and answer.status not in (404, 408, 429):
        store.end_work(article.pk, part_id, press, failed=SORRY[kind])
        _give_back(about)
        raise NotPossible(SORRY[kind], 502)


def collect(article: Article) -> bool:
    """Bring in what is ready. True when the article is no longer as it was."""
    moved = False
    for part_id, about in list(article.working.items()):
        if about.get("failed"):
            continue
        answer = writer.result(about["job"])
        status = answer.body.get("status") if answer.status == 200 else ""
        began = parse_datetime(str(about.get("at") or "")) or timezone.now()
        if status == "done":
            try:
                commands = _commands(article, part_id, about, answer.body.get("result") or {})
            except (NotAnArticle, KeyError, TypeError, ValueError):
                logger.exception("A change to article %s came back in a form that can't be used.", article.pk)
                status = "failed"
            else:
                user = _asked_by(about)
                store.end_work(article.pk, part_id, about["job"], commands=commands, user=user,
                               kind=ArticleEdit.PICTURE if about["kind"] == NEW_PICTURE else ArticleEdit.REWRITE)
                moved = True
                continue
        if status == "failed" or timezone.now() - began > LONGEST:
            store.end_work(article.pk, part_id, about["job"], failed=SORRY[about["kind"]])
            _give_back(about)
            moved = True
        elif answer.status == 404 and (position(article.document, part_id) >= 0 or part_id == "main-picture"):
            # The first request may never have arrived. The same job is charged and started once.
            if about.get("cost") and _asked_by(about):
                _charge(article, user=_asked_by(about), job=about["job"], cost=about["cost"])
            writer.ask(_request(article, part_id, about))
    return moved


def _asked_by(about: Mapping):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.filter(pk=about.get("user")).first()


def _commands(article: Article, part_id: str, about: Mapping, result: Mapping) -> List[Dict[str, Any]]:
    """The writer's answer as ordinary changes, so that undo and history work as for any other."""
    if about["kind"] == NEW_PICTURE:
        key = "pic-" + about["job"][:16].lower()
        previous = article.document["pictures"].get(
            article.document["main_picture"] if part_id == "main-picture"
            else article.document["parts"][position(article.document, part_id)]["picture"], {})
        picture = {"caption": previous.get("caption", ""), **result["picture"]}
        return [{"do": "keep-picture", "id": key, "picture": picture}, {"do": "show-picture", "part": part_id, "picture": key}]
    index = position(article.document, part_id)
    if index < 0:
        return []
    kind = article.document["parts"][index]["kind"]
    if kind in (LIST, QUOTE):
        return [{"do": "set", "part": part_id, "values": {"items": result["items"]}}]
    if kind == QUESTION:
        return [{"do": "words", "part": part_id, "at": "question", "html": inline.to_html(inline.from_plain(result["question"]))},
                {"do": "set", "part": part_id, "values": {"items": result["items"]}}]
    first, *more = [text for text in result["paragraphs"] if text.strip()]
    commands: List[Dict[str, Any]] = [{"do": "words", "part": part_id, "at": "text", "html": inline.to_html(first)}]
    after = part_id
    for text in more if kind == TEXT else []:
        added = new_id()
        commands.append({"do": "add", "after": after, "part": {"id": added, "kind": TEXT, "text": text}})
        after = added
    return commands
