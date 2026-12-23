"""What publishing asks of an article. Nothing outside this app reads anything else of it."""
from __future__ import annotations

from typing import Any, Dict

from .document import current_notes
from .models import Article
from .package import package


def package_of(article: Article) -> Dict[str, Any]:
    """The article as it is now, in the form every website gets. ``version`` changes with its content."""
    return package(article.document, article_id=article.pk)


def not_ready(article: Article) -> str:
    """Empty when the article may go live, else the one sentence the founder should read.

    A marked sentence is settled by changing it or by saying that it is right, so nothing here can stop an article for good.
    """
    if any(not about.get("failed") for about in article.working.values()):
        return "A change you asked for is still being made."
    marked = len(current_notes(article.document))
    if not marked:
        return ""
    return ("One place still needs a look from you. It is marked in the article." if marked == 1
            else f"{marked} places still need a look from you. They are marked in the article.")


def of(organization):
    """Every article of a startup, newest first."""
    return Article.objects.filter(organization=organization).order_by("-updated_at")
