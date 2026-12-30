"""What a founder may ask for here and what it costs, and which startup they act for."""
from __future__ import annotations

from content_factory.billing import (
    get_content_factory_article_cost_points,
    get_content_factory_content_island_topic_cost_points,
)

# Apps from before 25 December 2026 also read what GitHub allows and whether an article can be written straight into a
# website's code. Neither matters any more: an article is written and kept here, and its founder publishes it from its
# own page. So everybody gets one answer. Take it out on 1 July 2027.
OLDER_APPS = {
    "canGenerateArticle": False,
    "canPublishArticle": False,
    "stage": "github",
    "reasonCode": "github_required",
    "reason": "Connect GitHub to get started.",
    "publishingReasonCode": "github_required",
    "publishingReason": "Connect GitHub to get started.",
    "githubConnected": False,
    "accountStatus": "not_connected",
    "accountAccessVerified": False,
    "repositorySelected": False,
    "repositoryAccessVerified": False,
    "repositoryWriteVerified": False,
    "repositorySourceSha": None,
    "repositoryBranch": None,
    "integrationVerified": False,
    "routePath": "/articles",
    "surfaceLabel": "Articles",
    "nextStep": "repository",
    "verifiedAt": None,
}


def first_article_capability(state):
    """Project the first-article entitlement state as ``articleCapabilities.firstArticle``."""
    return {"version": state["version"], "status": state["status"], "free": bool(state["free"]),
        "attemptsUsed": state["attempts_used"], "attemptsAllowed": state["attempts_allowed"],
        "topicBatchFree": bool(state["topic_batch_free"]), "runId": state["run_id"], "limit": state["limit"],
        "deliveryMode": "content_only"}


def article_capabilities(*, domain="", user=None, first_article=None):
    """What a startup may ask for and what it costs.

    ``first_article`` is the entitlement state from first_article_entitlement: while the first article or the first
    topics are free, their price is 0.
    """
    from .service_capabilities import project_capabilities
    unit = get_content_factory_content_island_topic_cost_points(domain)
    prices = {"article": get_content_factory_article_cost_points(domain, user=user), "researchTopic": unit,
              "research": unit * 4, "islandResearch": unit, "automationResearch": unit * 3}
    found = {"version": 1, **OLDER_APPS, "canResearch": bool(domain), "canGeneratePortableDraft": bool(domain), "prices": prices}
    if first_article is not None:
        if first_article.get("free"):
            prices["article"] = 0
        if first_article.get("topic_batch_free"):
            prices.update(researchTopic=0, research=0)
        found["firstArticle"] = first_article_capability(first_article)
    return project_capabilities(found)


def founder_context_for_domain(user, domain):
    """The startup behind a website, for somebody who may act as its founder.

    It asks the rule that every page asks: people of a shared startup have equal rights, whoever made it, and an
    older startup belongs to whoever made it. Who was only invited to an older one is no founder of it, see
    ``founder_tools.startup_team.member_context_for_domain``.
    """
    from django.db.models import Q
    from founder_tools.membership import companies_for_user
    from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
    from founder_tools.services import FounderCompanyContext, get_or_create_founder_profile
    company = companies_for_user(user).filter(
        Q(membership_policy=VibeRaisingCompany.SHARED_ACCESS) | Q(profile__role=VibeRaisingProfile.ROLE_FOUNDER),
        organization__domain__iexact=domain).first()
    if company is None:
        raise PermissionError("This founder does not own the selected startup website.")
    profile = VibeRaisingProfile.objects.filter(user=user).first() or get_or_create_founder_profile(user)
    return FounderCompanyContext(profile=profile, company=company, organization=company.organization)


def writer_context(user, domain):
    """The startup behind a website, for somebody who may have an article written for it: who acts as its founder, or
    was invited to write. Raises ``PermissionError`` for anybody else."""
    from founder_tools.startup_team import member_context_for_domain
    try:
        return founder_context_for_domain(user, domain)
    except PermissionError:
        context = member_context_for_domain(user, domain, need="write_articles")
        if context is None:
            raise
        return context
