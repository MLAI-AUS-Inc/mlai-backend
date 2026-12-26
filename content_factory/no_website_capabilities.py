"""P1.6 (IF-P1-08): a startup with no website still writes copy-ready articles.

A company saved without a domain has the placeholder organisation
``startup-{pk}.invalid``. While ``MY_STARTUP_NO_WEBSITE_ARTICLES_ENABLED`` is
on, that startup:

- may write portable (copy-ready) articles from its one-line description, and
  is never sent to the repository step;
- is told to add its website, without any topic research being dispatched,
  when it asks for topics.

Every other organisation (a real website, or a switch off) keeps today's
behaviour: :func:`applies` is the only gate and is false for them.
"""
from __future__ import annotations

from django.conf import settings

FLAG = "MY_STARTUP_NO_WEBSITE_ARTICLES_ENABLED"

NO_WEBSITE_TOPICS_REFUSAL = {"detail": "Add your website first.", "reason": "no_website"}
# What the capabilities say instead of today's GitHub step ("Connect GitHub to
# get started."): there is no GitHub step for a startup with no website.
NO_WEBSITE_CAPABILITY_REASON = "Your articles are ready to copy. Add your website any time to publish them there."


def no_website_articles_enabled() -> bool:
    """True when ``MY_STARTUP_NO_WEBSITE_ARTICLES_ENABLED`` is on (code default off)."""
    return bool(getattr(settings, FLAG, False))


def applies(organization, config=None) -> bool:
    """True for a startup with no website while the switch is on.

    The switch is read first, so with it off no database read happens.
    """
    if organization is None or not no_website_articles_enabled():
        return False
    from .founder_journey_cohort import organization_has_website
    return not organization_has_website(organization)


def one_line_description(organization) -> str:
    """The startup's saved one-sentence description, whitespace-collapsed ("" when none)."""
    if organization is None or not getattr(organization, "pk", None):
        return ""
    from startup_updates.models import StartupProfile
    value = (StartupProfile.objects.filter(organization_id=organization.pk)
             .values_list("short_description", flat=True).first())
    return " ".join(str(value or "").split())


def apply_no_website_capabilities(capabilities, *, organization, config=None):
    """Return the article capabilities a no-website startup may act on.

    For an organisation where :func:`applies` is false the input is returned
    unchanged (the same object). Otherwise a copy where research and portable
    drafts depend on the one-line description, repository articles are off,
    the next step is never ``"repository"`` and nothing points at GitHub: the
    stage is ``"integration"`` (never ``"github"`` or ``"repository"``), the
    GitHub reason codes are cleared and the reasons are founder copy.
    """
    if not isinstance(capabilities, dict) or not applies(organization, config):
        return capabilities
    described = bool(one_line_description(organization))
    updated = {**capabilities, "canResearch": described, "canGeneratePortableDraft": described,
               "canGenerateArticle": False, "canPublishArticle": False, "stage": "integration",
               "reasonCode": "", "reason": NO_WEBSITE_CAPABILITY_REASON,
               "publishingReasonCode": "", "publishingReason": NO_WEBSITE_CAPABILITY_REASON}
    if updated.get("nextStep") == "repository":
        updated["nextStep"] = "articles"
    from .service_capabilities import project_capabilities
    return project_capabilities(updated)


def resolve_no_website_context(request):
    """The founder context when the selected startup has no website, else None.

    Returns None (the caller keeps its own, unchanged resolution) whenever a
    switch is off, the context cannot be resolved, or the startup has a website.
    """
    if not no_website_articles_enabled():
        return None
    from .vibe_marketing_views import _resolve_context_or_response
    context, error = _resolve_context_or_response(request, require_domain=False)
    if error is not None or context is None or not applies(context.organization):
        return None
    return context


def portable_no_website_context(request):
    """The founder context when the domain requirement is waived for this request, else None.

    It is waived only for a startup with no website (:func:`applies`), and only
    for an explicit, confirmed portable request. With the switch off this
    returns None before any read, so the caller's own resolution runs.
    """
    if not no_website_articles_enabled():
        return None
    from .portable_drafts import explicit_portable_request
    data = getattr(request, "data", None)
    if not hasattr(data, "get") or not explicit_portable_request(data):
        return None
    return resolve_no_website_context(request)


def resolve_portable_context_or_response(request):
    """``(context, error)`` for an owner operation that may run without a website.

    :func:`portable_no_website_context` decides the waiver. Everything else
    resolves exactly as ``_resolve_context_or_response`` does, with the same
    error responses.
    """
    context = portable_no_website_context(request)
    if context is not None:
        return context, None
    from .vibe_marketing_views import _resolve_context_or_response
    return _resolve_context_or_response(request)
