"""Read-only founder command offers; mutation endpoints retain fresh authority."""


def _disabled():
    return {"canCancel": False, "canDeny": False, "cancelCopy": None, "denyCopy": None, "cancelOutcome": None}


def cancel_outcome(run) -> dict:
    """What a stop may mean for the points of an article that is still being written."""
    from .billing_lineage import original_article_spend_for_run, paid_article_request
    from .first_article_entitlement import entitled_request
    request = run.run_request if isinstance(run.run_request, dict) else {}
    if entitled_request(request):
        return {"state": "no_charge", "points": None, "freeArticle": True}
    spend = original_article_spend_for_run(run) if paid_article_request(request) else None
    return {"state": "refund" if spend else "no_charge",
            "points": -spend.delta_microroo // 1_000_000 if spend else None, "freeArticle": False}


def article_controls(*, organization, company, user, run):
    """Offer only owner-scoped local commands, without reads from a worker.

    These booleans and conditional points copy are presentation hints. They do
    not stop a worker, promise a refund or settle a charge. Every command
    rechecks its original current scope and permission. Nothing of an article
    waits for an approval, so ``canDeny`` is never offered; released apps read it.
    """
    from django.contrib.auth import get_user_model
    from founder_articles.runs import kept
    from founder_articles.unwritten import closed
    from founder_tools.membership import companies_for_user
    from workflow_runs.models import ContentFactoryRun
    from .models import OrganizationContentConfig
    from .founder_journey_contract import _rights
    empty = _disabled()
    if run is None or user is None or organization is None or company is None:
        return empty
    fresh_user = get_user_model().objects.filter(pk=getattr(user, "pk", None), is_active=True).first()
    config = OrganizationContentConfig.objects.filter(organization_id=organization.pk).first()
    current = ContentFactoryRun.objects.filter(pk=run.pk, organization_id=organization.pk).first()
    if (fresh_user is None or config is None or current is None
            or current.run_id != run.run_id or current.domain != organization.domain
            or not companies_for_user(fresh_user).filter(pk=company.pk, organization_id=organization.pk).exists()):
        return empty
    _, writable, _, owner = _rights(organization, company, config, fresh_user)
    if not owner or not writable:
        return empty
    if current.status in {"completed", "cancelled", "denied"} or closed(current) or kept(current):
        return empty
    outcome = cancel_outcome(current)
    # It can be read only once it is finished, and then nobody stops it any more.
    if outcome["freeArticle"]:
        body = "There is no draft yet. We'll confirm whether your free article can be used again after the stop."
    elif outcome["state"] == "refund":
        body = f"{outcome['points']} points may be returned if no draft has been written. We'll confirm this after the stop."
    else:
        body = "We'll stop this article. There is no draft yet."
    return {"canCancel": True, "canDeny": False,
        "cancelCopy": {"headline": "Stop this article?", "body": body, "button": "Stop article"},
        "denyCopy": None, "cancelOutcome": outcome}
