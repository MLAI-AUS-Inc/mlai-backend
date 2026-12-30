"""An article that was written while we got its website ready, when we then can't add articles to that website.

Nobody writes before a website is connected, but may as soon as it is. For a few websites it turns out only then that
nothing can go on them. The draft stays. What it took goes back: its points, or the free first article.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging

from django.utils import timezone

from .models import Article

logger = logging.getLogger(__name__)
RECENT = timedelta(days=13)
WHY = "MLAI can't add articles to this website."


def give_back(now: datetime) -> int:
    """How many articles were given back now. Asked every minute, and nothing is given back twice."""
    return sum(_give_back(run) for run in _written_for_nothing(now - RECENT))


def came_back(organization) -> str:
    """What a founder got back, in one sentence for beside the words about their website. Empty when it was nothing."""
    from content_factory.billing_lineage import original_article_spend_for_run
    from content_factory.first_article_entitlement import was_returned

    from .unwritten import paid_back

    written = _written_for_nothing(timezone.now() - RECENT, organization)
    spends = {spend.pk: spend for run in written if paid_back(run) and (spend := original_article_spend_for_run(run))}
    if spends:
        points = sum(-spend.delta_microroo for spend in spends.values()) // 1_000_000
        return f"The {points} points for your {'article' if len(spends) == 1 else 'articles'} are back."
    return "You still have your free article." if any(was_returned(run) for run in written) else ""


def _written_for_nothing(since: datetime, organization=None) -> list:
    from website_adapter import takes_no_articles

    return [article.run for organization_id, began, ended in takes_no_articles(since, organization)
            for article in Article.objects.filter(organization_id=organization_id, run__created_at__range=(began, ended)).select_related("run")]


def _give_back(run) -> bool:
    from content_factory.billing_lineage import ARTICLE_CHARGE_PREFIX, original_article_spend_for_run
    from content_factory.first_article_entitlement import entitled_request, return_entitlement
    from integrations.services.article_generation import refund_content_factory_request_for_user

    from .unwritten import paid_back

    if entitled_request(run.run_request):
        returned = return_entitlement(run)
    else:
        spend = None if paid_back(run) else original_article_spend_for_run(run)
        returned = spend is not None and spend.user is not None and refund_content_factory_request_for_user(
            user=spend.user, actor_id=spend.created_by_slack_id or "", resolved_domain=run.domain, reason=WHY,
            article_request={**run.run_request, "client_request_id": spend.idempotency_key.removeprefix(ARTICLE_CHARGE_PREFIX)}) is not None
    if returned:
        logger.info("founder_article_nowhere_to_go run=%s organization=%s", run.run_id, run.organization_id)
    return returned
