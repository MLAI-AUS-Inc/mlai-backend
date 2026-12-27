"""What publishing asks of an article. Nothing outside this app reads anything else of it."""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

from django.db.models import Exists, F, Func, OuterRef, Q, TextField, Value
from django.db.models.fields.json import KT

from . import quick_answers
from .document import current_notes
from .models import Article
from .package import body_markdown, package, version_of

_known: Dict[tuple, Tuple[str, int, bool]] = {}


def package_of(article: Article) -> Dict[str, Any]:
    """The article as it is now, in the form every website gets. ``version`` changes with its content."""
    return package(article.document, article_id=article.pk)


def _worked_out(article: Article) -> Tuple[str, int, bool]:
    """The version, how many places are marked, and whether it has a body. Once for each change, because lists ask for every article."""
    key = (article.pk, article.number, article.updated_at)
    found = _known.get(key)
    if found is not None:
        return found  # Keep the deferred document on an ordinary list unread.
    document = article.document
    result = version_of(document), len(current_notes(document)), bool(body_markdown(document))
    if quick_answers.KEY not in document:
        if len(_known) >= 5_000:
            _known.clear()
        _known[key] = result
    return result


def version(article: Article) -> str:
    """The ``version`` of the package, without making the package."""
    return _worked_out(article)[0]


def marked_places(article: Article) -> int:
    """How many places still need a look from the founder."""
    return _worked_out(article)[1]


def not_ready(article: Article) -> str:
    """Empty when the article may go live, else the one sentence the founder should read.

    A marked sentence is settled by changing it or by saying that it is right, and an empty article by writing in it, so nothing here
    can stop an article for good.
    """
    if any(not about.get("failed") for about in article.working.values()):
        return "A change you asked for is still being made."
    if not _worked_out(article)[2]:
        return "There is nothing to read in this article yet."
    marked = marked_places(article)
    if not marked:
        return ""
    return ("One place still needs a look from you. It is marked in the article." if marked == 1
            else f"{marked} places still need a look from you. They are marked in the article.")


def _deleted():
    """Whether the founder deleted an article. Its run says so; the article itself is kept."""
    from content_factory.founder_journey import HIDDEN_CANCELLATIONS
    from content_factory.run_cancellation import DRAFT_DELETE_HIDES_STATUSES, DRAFT_DELETED_AT_KEY
    from workflow_runs.models import ContentFactoryRun

    return Exists(ContentFactoryRun.objects.filter(
        Q(status="cancelled", result__cancellation_reason__in=HIDDEN_CANCELLATIONS)
        | Q(status__in=DRAFT_DELETE_HIDES_STATUSES, result__has_key=DRAFT_DELETED_AT_KEY), pk=OuterRef("run_id")))


def of(organization):
    """Every article of a startup that the founder has not deleted, newest first. The document is only read when it is needed."""
    return Article.objects.filter(~_deleted(), organization=organization).order_by("-updated_at").defer("document")


def deleted_runs(organization):
    """The runs whose article the founder deleted, for the older lists, which know an article by its run."""
    return Article.objects.filter(_deleted(), organization=organization).values("run__run_id")


def being_written(organization):
    """The runs whose article is still to come. The writer names it to the older lists a few minutes before it is finished."""
    from workflow_runs.models import ContentFactoryRun
    from .runs import MARK

    return ContentFactoryRun.objects.filter(
        organization=organization, founder_article__isnull=True, **{f"run_request__{MARK}": True}).values("run_id")


def listed(organization) -> List[Dict[str, Any]]:
    """The articles of a startup for a list. A document is long, so only what a list shows is read of it."""
    picture = Func(F("document"), Value("pictures"), KT("document__main_picture"), Value("url"),
                   function="jsonb_extract_path_text", output_field=TextField())
    rows = of(organization).annotate(title=KT("document__title"), description=KT("document__description"), picture=picture).values(
        "id", "title", "description", "picture", "created_at", "updated_at", "run__run_id")
    return [{"id": str(row["id"]), "runId": row["run__run_id"], "title": row["title"], "description": row["description"],
             "picture": row["picture"] or "", "createdAt": row["created_at"], "updatedAt": row["updated_at"]} for row in rows]


_REVIEW = "founder-article-quick-answers-v1"


def _reference(article, user_id, layout, displayed):
    return [str(article.pk), str(article.organization_id), str(user_id), article.number, layout, displayed]


def review_state(article, user_id, look, displayed):
    """Only a frame with the pinned look can acknowledge this version. An empty group is also a new design."""
    from django.core import signing

    state = quick_answers.editor_state(article.document, look)
    if state and user_id is not None and quick_answers.compatible(article.document, look):
        state["review"] = signing.dumps(_reference(article, user_id, state["layout"], displayed), salt=_REVIEW)
    return state


def reviewed(article, user, review, connection, setup) -> bool:
    """Called under the publish lock. Recheck the exact article, requester, approved layout and destination."""
    from django.core import signing
    from website_adapter.presentation import method_digest, scope_digest, supported
    from . import look

    pin = article.document.get(quick_answers.KEY)
    if pin is None:
        return True
    if (not review or not isinstance(review, str) or not connection or not setup or connection.state != "connected"
            or connection.organization_id != article.organization_id or connection.pk != setup.connection_id
            or not supported(setup.method) or pin["method_digest"] != method_digest(setup.method)
            or pin["scope_digest"] != scope_digest(connection, setup)
            or not quick_answers.compatible(article.document, look.read(setup.look))):
        return False
    try:
        grant = signing.loads(review, salt=_REVIEW, max_age=900)
    except (signing.BadSignature, ValueError, TypeError):
        return False
    layout = quick_answers.layout(article.document, quick_answers.resolve(article.document))
    return grant == _reference(article, user.pk, layout, version(article))
