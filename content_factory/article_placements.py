"""Which of a startup's articles are on the website it has now.

An article can leave that website without being deleted here: it was taken off it, or the startup has another website by
now and the article stayed on the one before. Each of these left a receipt with the operations of that website, and the
lists of articles go by the receipts.
"""
from __future__ import annotations

import uuid

from django.db.models import Q

from .models import ArticlePublishStatus, WrittenArticle
from .website_models import WebsiteConnectionOperation

#: The receipt of a job that took articles off a website.
ACTION = "remove-articles"
PUBLISHED = (ArticlePublishStatus.MERGED, ArticlePublishStatus.LIVE)


def archive_records(organization):
    """The articles that were taken off a website, by their id."""
    receipts = WebsiteConnectionOperation.objects.filter(
        connection__organization=organization, action=ACTION, state="completed",
    ).exclude(payload__scope="withdraw").values_list("payload__inventory__selected", flat=True)
    return {item["id"]: item for rows in receipts if rows for item in rows}


def retained_placements(organization):
    """The articles that stayed on a website which the startup has left, by their id, each with that website."""
    receipts = WebsiteConnectionOperation.objects.filter(
        connection__organization=organization, action="disconnect", payload__has_key="retained_placements",
    ).order_by("created_at", "pk").values_list("payload__retained_placements", flat=True)
    return {item["id"]: item for rows in receipts for item in rows}


def inactive_placements(organization):
    return {**retained_placements(organization), **archive_records(organization)}


def current_articles(organization):
    return WrittenArticle.objects.filter(organization=organization).exclude(pk__in=inactive_placements(organization))


def shown_articles(organization):
    """The current articles that a founder still sees here: all but the ones they deleted and the ones that are still being written.

    A deleted one may still be live, on a website they disconnected. Its topic stays covered. One that is still being
    written is shown as that. These lists would say that it was approved and is on its way to the website.
    """
    from founder_articles.publishing import being_written, deleted_runs

    return (current_articles(organization).exclude(source_run_id__in=deleted_runs(organization))
            .exclude(source_run_id__in=being_written(organization)))


def leave_behind(connection):
    """The startup chose another website. What was published on this one stays there, and leaves the lists here. Call it
    inside the transaction that makes the change."""
    rows = WrittenArticle.objects.select_for_update().filter(organization=connection.organization_id).exclude(
        pk__in=inactive_placements(connection.organization_id)).filter(
            Q(publish_status__in=(*PUBLISHED, ArticlePublishStatus.PR_OPEN)) | Q(on_main_verified_at__isnull=False)
            | Q(live_verified_at__isnull=False) | Q(pr_merged_at__isnull=False)).order_by("pk")
    website = {"connectionId": str(connection.pk), "repositoryId": str(connection.repository_id), "githubRepo": connection.github_repo,
               "branch": connection.branch, "appRoot": connection.app_root, "siteUrl": connection.site_url}
    placements = [{**website, "id": str(row.pk), "title": row.title, "path": row.content_path, "canonicalPath": row.canonical_path,
                   "published": row.publish_status in PUBLISHED, "sourceRunId": row.source_run_id} for row in rows]
    if placements:
        WebsiteConnectionOperation.objects.create(
            connection=connection, generation=connection.generation, idempotency_key=f"{connection.pk}:left:{uuid.uuid4()}",
            action="disconnect", state="completed", payload={"retained_placements": placements},
            receipt={"status": "completed", "message": "Another website was connected. These articles stay on this one."})
