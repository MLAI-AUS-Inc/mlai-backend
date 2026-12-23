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
# One part written again, another picture in place of one, or a picture added after a part.
REWRITE, NEW_PICTURE, ADD_PICTURE = "rewrite", "picture", "add"
LONGEST = timedelta(minutes=15)
A_DAY = 100
SORRY = {REWRITE: "That change could not be made. Your words are as they were. Please try again.",
         NEW_PICTURE: "The new picture could not be made. Nothing changed, and any points were returned.",
         ADD_PICTURE: "The picture could not be made. Any points were returned."}
GONE = "The place for that picture is no longer in the article. Any points were returned."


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


def _shown(document: Mapping, part_id: str) -> Mapping:
    """The picture that is there now, or an empty one."""
    index = position(document, part_id)
    key = document["main_picture"] if part_id == "main-picture" else document["parts"][index].get("picture") if index >= 0 else ""
    return document["pictures"].get(key, {})


def _has_place(document: Mapping, part_id: str, kind: str) -> bool:
    """Whether the result of this change still has somewhere to go."""
    index = position(document, part_id)
    if kind == NEW_PICTURE:
        return part_id == "main-picture" or index >= 0 and document["parts"][index]["kind"] == PICTURE
    return index >= 0


def _request(article: Article, part_id: str, about: Mapping) -> Dict[str, Any]:
    """Everything the writer needs. It reads nothing about the website."""
    document, index = article.document, position(article.document, part_id)
    request = {"job": about["job"], "domain": article.organization.domain, "title": document["title"],
               "description": document["description"], "words": about["words"]}
    if about["kind"] != REWRITE:
        now = _shown(document, part_id) if about["kind"] == NEW_PICTURE else {}
        asked_by_run = article.run.run_request if article.run_id and isinstance(article.run.run_request, dict) else {}
        return {**request, "kind": "picture", "place": "main" if part_id == "main-picture" else "body",
                "picture": {name: now.get(name, "") for name in ("asked", "alt", "caption")},
                "stock": asked_by_run.get("image_source") == "stock"}
    request["kind"] = "rewrite"
    near = [package.part_markdown(part, document) for part in document["parts"][max(0, index - 3):index + 3] if part["id"] != part_id]
    return {**request, "part": {key: value for key, value in document["parts"][index].items() if key != "id"}, "near": near}


def start(article: Article, part_id: str, kind: str, words: str, *, press: str, user) -> None:
    index = position(article.document, part_id)
    part = article.document["parts"][index] if index >= 0 else None
    if kind != REWRITE:
        if not _has_place(article.document, part_id, kind):
            raise NotPossible("That part is no longer in the article.")
        if kind == ADD_PICTURE and not words:
            raise NotPossible("Say what the picture should show.", 400)
        cost = picture_cost(article.organization)
        if cost is None:
            raise NotPossible("New pictures can't be made right now.")
    else:
        if part is None or part["kind"] not in (TEXT, HEADING, LIST, QUOTE, QUESTION):
            raise NotPossible("That part is no longer in the article." if part is None else "That part can't be rewritten.")
        if not words:
            raise NotPossible("Say what should change.", 400)
        # Each one is paid for by MLAI, so a script or a stuck app must not ask without end.
        if article.edits.filter(kind=ArticleEdit.REWRITE, created_at__gte=timezone.now() - timedelta(days=1)).count() >= A_DAY:
            raise NotPossible(f"That is {A_DAY} changes to this article in one day. You can keep typing in it yourself, and ask again tomorrow.", 429)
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
        status, why = answer.body.get("status") if answer.status == 200 else "", SORRY[about["kind"]]
        if status == "done" and not _has_place(article.document, part_id, about["kind"]):
            status, why = "failed", GONE if about["kind"] != REWRITE else "The part you asked to change is no longer in the article."
        if status == "done":
            try:
                commands = _commands(article, part_id, about, answer.body.get("result") or {})
            except (NotAnArticle, KeyError, TypeError, ValueError):
                logger.exception("A change to article %s came back in a form that can't be used.", article.pk)
                status = "failed"
            else:
                store.end_work(article.pk, part_id, about["job"], commands=commands, user=_asked_by(about),
                               kind=ArticleEdit.REWRITE if about["kind"] == REWRITE else ArticleEdit.PICTURE)
                moved = True
                continue
        elif status == "failed" and about["kind"] == REWRITE and isinstance(answer.body.get("reason"), str):
            why = " ".join(answer.body["reason"].split())[:300] or why  # What the founder has to add, in the writer's words.
        if status == "failed" or timezone.now() - (_when(about) or timezone.now()) > LONGEST:
            store.end_work(article.pk, part_id, about["job"], failed=why)
            _give_back(about)
            moved = True
        elif answer.status == 404 and _has_place(article.document, part_id, about["kind"]):
            # The first request may never have arrived. The same job is charged and started once.
            if about.get("cost") and _asked_by(about):
                _charge(article, user=_asked_by(about), job=about["job"], cost=about["cost"])
            writer.ask(_request(article, part_id, about))
    return moved


def settle(article: Article, *, forget_before) -> bool:
    """For the check that runs every minute: finish what was asked for here, also when nobody comes back to look."""
    try:
        moved = collect(article)
        old = [part for part, about in article.working.items() if about.get("failed") and (_when(about) or forget_before) <= forget_before]
        if old:
            store.forget(article.pk, old)
        return moved
    except Exception:
        logger.exception("What was asked for on article %s could not be settled.", article.pk)
        return False


def _when(about: Mapping):
    return parse_datetime(str(about.get("at") or ""))


def _asked_by(about: Mapping):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.filter(pk=about.get("user")).first()


def _commands(article: Article, part_id: str, about: Mapping, result: Mapping) -> List[Dict[str, Any]]:
    """The writer's answer as ordinary changes, so that undo and history work as for any other."""
    if about["kind"] != REWRITE:
        key = "pic-" + about["job"][:16].lower()
        keep = {"do": "keep-picture", "id": key, "picture": {"caption": _shown(article.document, part_id).get("caption", ""), **result["picture"]}}
        if about["kind"] == ADD_PICTURE:
            return [keep, {"do": "add", "after": part_id, "part": {"id": new_id(), "kind": PICTURE, "picture": key}}]
        return [keep, {"do": "show-picture", "part": part_id, "picture": key}]
    kind = article.document["parts"][position(article.document, part_id)]["kind"]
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
