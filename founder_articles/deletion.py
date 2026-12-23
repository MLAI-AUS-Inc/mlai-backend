"""A founder throws an article away.

Only that article goes. Other drafts on its topic stay, what its run did and what it cost stay as they are, and its
topic may be written about again. An article that is on the founder's website has to be taken off there first.
"""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from . import website
from .models import Article


class NotPossible(Exception):
    """The article stays. The words are for the founder."""


@transaction.atomic
def delete(article: Article) -> None:
    from content_factory.run_cancellation import DRAFT_DELETED_AT_KEY
    from content_factory.vibe_marketing_views import forget_deleted_draft
    from workflow_runs.models import ContentFactoryRun

    article = Article.objects.select_for_update(of=("self",)).select_related("organization").get(pk=article.pk)
    reason = website.reason_to_keep(article)
    if reason:
        raise NotPossible(reason)
    run = ContentFactoryRun.objects.select_for_update().filter(pk=article.run_id).first()
    if run is None:
        article.delete()
        return
    result = {DRAFT_DELETED_AT_KEY: timezone.now().isoformat(), **(run.result if isinstance(run.result, dict) else {})}
    # Not ``save``: refunds and alerts go by the time a run last changed, and nothing about the run changed.
    ContentFactoryRun.objects.filter(pk=run.pk).update(result=result)
    forget_deleted_draft(article.organization, run)
