"""Saving articles. Every change is one row that is never altered, and the article is where they lead."""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Set

from django.db import transaction

from . import edits, quick_answers
from .document import checked, signed
from .models import Article, ArticleEdit


class Saved(NamedTuple):
    article: Article
    touched: Set[str]


class ChangedElsewhere(Exception):
    """The words this change is about were changed by someone else after the page last looked."""


class NothingToTakeBack(Exception):
    pass


def keep(run, document: Mapping, *, composition=None) -> Article:
    """The article of a run. The first hand-over counts: later ones never replace what a founder may have changed."""
    clean = signed(checked(document), _name_of(run.organization))
    article, _ = Article.objects.get_or_create(run=run, defaults={
        "organization_id": run.organization_id, "document": quick_answers.for_draft(clean, composition, run.organization)})
    return article


def _name_of(organization) -> str:
    """The name a startup goes by in public."""
    from content_factory.models import OrganizationContentConfig

    brand = OrganizationContentConfig.objects.filter(organization=organization).values_list("brand_name", flat=True).first()
    return str(brand or "").strip() or organization.name


def _history(article: Article) -> Iterable[Dict[str, Any]]:
    return article.edits.order_by("-number").values("number", "kind", "takes_back").iterator(chunk_size=100)


def state(article: Article) -> Dict[str, Any]:
    """What the page needs to know beside the words."""
    return {"number": article.number, "undo": edits.next_to_undo(_history(article)) is not None,
            "redo": edits.next_to_redo(_history(article)) is not None,
            "working": {part: about["kind"] for part, about in article.working.items() if not about.get("failed")},
            "failed": {part: about["failed"] for part, about in article.working.items() if about.get("failed")}}


def again(article: Article, press: str) -> Optional[Saved]:
    """The outcome of a save that was sent twice."""
    before = article.edits.filter(press=press).first()
    return Saved(article, edits.touched(before.change)) if before else None


def _write(article: Article, result: edits.Changed, *, kind: str, press: str, user, takes_back: Optional[int] = None) -> Saved:
    article.document, article.number = result.document, article.number + 1
    article.save(update_fields=["document", "number", "working", "updated_at"])
    ArticleEdit.objects.create(article=article, number=article.number, press=press, kind=kind, takes_back=takes_back,
                               change=result.change, made_by=user)
    return Saved(article, result.touched)


def touched_since(article: Article, number: int) -> Set[str]:
    changes = article.edits.filter(number__gt=number).values_list("change", flat=True)
    return set().union(*(edits.touched(change) for change in changes))


@transaction.atomic
def edit(article_id, commands: List[Mapping], *, number: int, press: str, user, kind: str = ArticleEdit.EDIT, own: bool = False) -> Saved:
    """Save a change. It counts when nobody else changed the same parts since ``number``."""
    article = Article.objects.select_for_update().get(pk=article_id)
    before = again(article, press)
    if before:
        return before
    result = edits.changed(article.document, commands, own=own)
    if number < article.number and result.touched & touched_since(article, number):
        raise ChangedElsewhere
    return _write(article, result, kind=kind, press=press, user=user) if result.change else Saved(article, set())


@transaction.atomic
def step(article_id, kind: str, *, press: str, user) -> Saved:
    """Undo the newest change that is still in the article, or redo the newest undo."""
    article = Article.objects.select_for_update().get(pk=article_id)
    before = again(article, press)
    if before:
        return before
    number = (edits.next_to_undo if kind == ArticleEdit.UNDO else edits.next_to_redo)(_history(article))
    if number is None:
        raise NothingToTakeBack
    result = edits.put_back(article.document, article.edits.get(number=number).change)
    return _write(article, result, kind=kind, press=press, user=user, takes_back=number)


@transaction.atomic
def start_work(article_id, part: str, about: Mapping) -> bool:
    """Note that a change is being made for one part. False when one already is."""
    article = Article.objects.select_for_update().get(pk=article_id)
    if part in article.working and not article.working[part].get("failed"):
        return False
    article.working = {**article.working, part: dict(about)}
    article.save(update_fields=["working"])
    return True


@transaction.atomic
def forget(article_id, parts: Iterable[str]) -> None:
    """Drop old news of changes that could not be made."""
    article = Article.objects.select_for_update().get(pk=article_id)
    article.working = {part: about for part, about in article.working.items() if part not in parts or not about.get("failed")}
    article.save(update_fields=["working"])


@transaction.atomic
def end_work(article_id, part: str, job: str, *, commands: Optional[List[Mapping]] = None, kind: str = "", user=None,
             failed: str = "") -> Saved:
    """A change that was asked for is done, or could not be made. It goes in once, however often this runs."""
    article = Article.objects.select_for_update().get(pk=article_id)
    about = article.working.get(part, {})
    if about.get("job") != job or about.get("failed"):
        return Saved(article, set())
    article.working = {key: value for key, value in article.working.items() if key != part}
    if failed:
        # Kept until the next try, so that a founder who was away still learns of it.
        article.working[part] = {**about, "failed": failed}
    if commands and not again(article, job):
        try:
            result = edits.changed(article.document, commands, own=True)
        except (edits.NoSuchPart, ValueError):
            result = None  # The founder took the part out while its change was being made.
        if result and result.change:
            return _write(article, result, kind=kind, press=job, user=user)
    article.save(update_fields=["working"])
    return Saved(article, set())
