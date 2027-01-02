"""Versioned account-only previews and commands for a founder's reviewed orders."""

import re

from django.conf import settings
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from content_factory.article_briefs import BriefError
from content_factory.article_briefs_store import locked_briefs, open_briefs
from content_factory.founder_journey_contract import FounderContractMismatch, _schema, _validate

from .my_startup_research_views import _ResearchAccess


def _input(request, name, *, command=False):
    """Enforce closed, versioned JSON. Never echo submitted text in errors."""
    defs = _schema()["$defs"]
    try:
        _validate(request.data, defs[name], defs)
    except FounderContractMismatch:
        raise ValidationError({"detail": "Check the request version and fields."}) from None
    if command:
        key = request.data["clientRequestId"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key) or key != request.headers.get("Idempotency-Key"):
            raise ValidationError({"detail": "Use the same request key for this action and its retries."})
    return request.data


def _result(company, **fields):
    return Response({"companyId": str(company.pk), "version": 1, **fields})


def _require_orders():
    if not settings.MY_STARTUP_REVIEWED_ORDERS_ENABLED:
        raise BriefError(409, "orders_paused", "New orders are paused. Your brief is still saved.")


def _lookup(context, user, request_id):
    from content_factory.reviewed_orders import lookup

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
        raise NotFound()
    row = lookup(context, user, request_id)
    if row is None:
        raise NotFound()
    return row


def _suggestion(ctx):
    """Provide an exact, re-resolvable suggestion only for a new guided brief."""
    from content_factory import content_first_article as cards
    from content_factory.research_history import research_run

    if not cards.card_enabled():
        return None
    org = ctx.organization
    config = cards.cohorts._config_for(org)
    if config is None or cards._in_flight_article_run(org):
        return None
    topic = cards.first_topic(organization=org, company=ctx.company, config=config)
    if not topic or not topic.get("title") or len(topic["title"]) > 160:
        return None
    selection = {"runId": None, "candidateId": topic["id"], "resultRevision": None}
    if topic["source"] == "research":
        run_id = topic.get("sourceRunId")
        run = research_run(ctx, run_id, selected_id=topic["id"]) if run_id else None
        matches = [item for item in (run or {}).get("results", []) if item["candidateId"] == topic["id"]
                   and item["selectableNow"] and item["query"] == topic["keyword"]]
        if len(matches) != 1:
            return None
        selection.update(runId=run_id, resultRevision=matches[0]["resultRevision"])
    return {"initialIdea": topic["title"], "reviewTitle": topic["title"], "selection": selection}


def _usual_reader(ctx, config, briefs):
    """Who this author writes for when no saved audience is approved, so nobody describes them twice.

    The reader of their newest brief, else the customer that their first article
    card names. Only a starting value for a private brief: nothing is approved.
    """
    from content_factory import content_first_article as cards

    last = next((brief["reader"] for brief in briefs if brief["reader"]), None)
    if last:
        description = last["description"]
    else:
        facts = cards.profile_facts(ctx.company, ctx.organization, config)
        description = (cards.audience_for(ctx.organization, config, facts) or {}).get("description")
    description = " ".join((description or "").split())
    return {"mode": "article_only", "description": description} if 3 <= len(description) <= 280 else None


class ReviewedWorkspaceView(_ResearchAccess):
    """Restore just this author's work alongside the startup's accessible library."""

    def get(self, request):
        from content_factory import reviewed_lifecycle as life
        from content_factory.billing import get_content_factory_research_cost_points
        from content_factory.editorial_catalog import catalog_payload
        from content_factory.first_article_entitlement import quote_is_free, topic_batch_free
        from content_factory.reviewed_inputs import brief_defaults

        ctx, user = self.context(), request.user
        with open_briefs(ctx, user) as session:
            from content_factory.founder_journey_cohort import organization_has_website
            from content_factory.reviewed_inputs import _profile
            from content_factory.reviewed_orders import _first_article, require_site_for_writing
            profile = _profile(session)
            defaults = brief_defaults(session, profile=profile)
            org = session._context.organization
            address = profile.get("address", org.domain) if organization_has_website(org) else ""
            site_issue = ""
            accepted = request.headers.get("Accept", "")
            ideas = "application/vnd.mlai.article-ideas+json" in accepted
            options = ideas or "application/vnd.mlai.article-options+json" in accepted
            if options:
                try:
                    require_site_for_writing(session._config, first=_first_article(org))
                except BriefError as error:
                    site_issue = error.payload["code"]
            approved = catalog_payload(session.strategy)["audience_options"]
            readers = []
            for audience in approved:
                if audience.get("status") != "approved":
                    continue
                description = " ".join((audience.get("description") or audience.get("reader_task") or "").split())
                if 3 <= len(description) <= 280:
                    readers.append({"mode": "approved", "id": audience["id"], "version": audience["version"],
                                    "description": description})
            one_off, config = session.can_use_one_off, session._config
            ctx = session._context
            founder = ctx.role == "owner"
        from content_factory.service_capabilities import reviewed_start_enabled
        article_enabled = reviewed_start_enabled("article")
        research_enabled = reviewed_start_enabled("research")
        enabled = article_enabled or research_enabled
        free = article_enabled and founder and quote_is_free(organization=ctx.organization, user=user,
                                         data={"delivery_mode": "content_only", "delivery_mode_confirmed": True})
        price = get_content_factory_research_cost_points(ctx.organization.domain, 4)
        cost = "Free" if enabled and founder and topic_batch_free(ctx.organization, user) else f"{price} points"
        # Older brief clients demand an empty activeOperations array. Join by
        # opaque brief id in this version only. Never infer a job from a title.
        receipts = life.receipts(ctx, user)
        briefs = self.service().list()
        if one_off and not readers and (usual := _usual_reader(ctx, config, briefs)):
            defaults["reader"] = usual
        first = _suggestion(ctx) if article_enabled and founder and not briefs and not receipts else None
        extra = {}
        hint = f"4 ideas · {cost}"
        if options:
            extra = dict(siteAddress=address, draftSiteIssue=site_issue, canStartResearch=founder and research_enabled and bool(address)
                         and not profile.get("blocked"), canStartDraft=article_enabled and not site_issue and not profile.get("blocked"),
                         needsSiteReview=bool(profile.get("blocked")))
            if not extra["canStartResearch"]:
                hint = "Search paused" if not research_enabled else "Review your website address"
        if ideas:
            from content_factory import idea_search
            from content_factory.reviewed_inputs import can_suggest
            extra.update(searches=idea_search.under_way(ctx, user), ideaOffer=idea_search.offer(
                ctx, user, suggests=can_suggest(profile), blocked=(
                    "member" if not founder else "paused" if not research_enabled else "address" if not address
                    else "review" if profile.get("blocked") else None)))
        return _result(self.company, briefs=briefs, defaults=defaults, receipts=receipts, **extra,
                       canResearch=founder and (options or research_enabled), firstSuggestion=first,
                       library=life.library(ctx, user, "", 1), enabled=enabled, canUseOneOff=one_off,
                       readers=readers, firstDraftFree=free, researchHint=hint,
                       searchProvider="DataForSEO")


class ReviewedLibraryView(_ResearchAccess):
    """Read-only search. Keep founder queries out of URLs and access logs."""

    def post(self, request):
        from content_factory.reviewed_lifecycle import library

        data = _input(request, "ReviewedLibraryRequestV1")
        return _result(self.company, library=library(self.context(), request.user, data["query"], data["page"]))


class ReviewedQuoteView(_ResearchAccess):
    """Get an expiring preview without granting, billing or dispatching work."""

    def post(self, request, brief_id):
        from content_factory.reviewed_orders import quote

        _require_orders()
        data = _input(request, "ReviewedQuoteRequestV1")
        value = quote(self.context(), request.user, str(brief_id), data["expectedRevision"],
                      data["product"], data["scope"], anyway=data.get("writeAnyway") is True)
        return _result(self.company, quote=value)


class ReviewedOrderView(_ResearchAccess):
    """Submit one exact quote. A replay can read a previous order during a write pause."""

    def post(self, request, brief_id):
        from content_factory.reviewed_lifecycle import receipt
        from content_factory.reviewed_orders import place

        data = _input(request, "ReviewedOrderRequestV1", command=True)
        ctx, user = self.context(), request.user
        row = place(ctx, user, str(brief_id), data["expectedRevision"], data["product"],
                    data["scope"], data["quoteId"], data["clientRequestId"], anyway=data.get("writeAnyway") is True)
        row.refresh_from_db()
        return _result(self.company, receipt=receipt(ctx, user, row))


class ReviewedReceiptView(_ResearchAccess):
    """A lookup recovers an acknowledged order without re-submitting the command."""

    allow_receipt_recovery = True

    def get(self, request, request_id):
        from content_factory.reviewed_lifecycle import receipt

        ctx, user = self.context(), request.user
        return _result(self.company, receipt=receipt(ctx, user, _lookup(ctx, user, request_id)))


class ArticleSearchView(_ResearchAccess):
    """One search for ideas, by the founder's own order or by its run: what Roo is doing, then what it found."""

    allow_receipt_recovery = True

    def get(self, request, request_id=None, run_id=None):
        from content_factory.idea_search import search_page

        ctx, user = self.context(), request.user
        row = _lookup(ctx, user, request_id) if request_id else None
        page = search_page(ctx, user, row=row, run_id=run_id)
        if page is None:
            raise NotFound()
        return _result(self.company, search=page)


class ArticleIdeasView(_ResearchAccess):
    """Every idea that an earlier search found and that can still be picked, each once. It starts no search."""

    def get(self, request):
        from content_factory.idea_search import waiting_ideas

        return _result(self.company, ideas=waiting_ideas(self.context(), request.user))


class ReviewedControlView(_ResearchAccess):
    """Stopping and replacing are separate, explicit commands on the original receipt."""

    allow_receipt_recovery = True

    def post(self, request, request_id):
        from content_factory.reviewed_lifecycle import control

        data = _input(request, "ReviewedControlRequestV1", command=True)
        if (data["action"] == "stop") != (data["replacement"] is None):
            raise ValidationError({"detail": "Choose one action and confirm it."})
        if data["action"] == "switch":
            _require_orders()
        ctx, user = self.context(), request.user
        result = control(ctx, user, _lookup(ctx, user, request_id), data["action"],
                         data["replacement"], data["clientRequestId"])
        return _result(self.company, receipt=result)


class ReviewedFeedbackView(_ResearchAccess):
    """Dismiss an exact accessible candidate or undo that dismissal without starting work."""

    def post(self, request, run_id):
        from content_factory.models import TopicFeedback
        from content_factory.research_history import research_run
        from content_factory.topic_feedback import (
            normalize_topic_feedback_keyword, record_topic_feedback, restore_topic_feedback,
        )

        data = _input(request, "ReviewedFeedbackV1")
        ctx = self.context()
        with locked_briefs(ctx, request.user, write=True):
            run = research_run(ctx, run_id, selected_id=data["candidateId"])
            if run is None:
                raise NotFound()
            option = next((row for row in run["results"] if row["candidateId"] == data["candidateId"]
                           and row["resultRevision"] == data["resultRevision"]), None)
            if not option or len(option["query"]) > 500 or len(run_id) > 120:
                raise BriefError(409, "selection_changed", "Reload this search before changing it.")
            keyword = option["query"]
            existing = TopicFeedback.objects.select_for_update().filter(
                organization=ctx.organization, feedback_type="declined",
                keyword_normalized=normalize_topic_feedback_keyword(keyword), restored_at__isnull=True,
            ).first()
            source = f"reviewed_ideas:{request.user.pk}"
            if existing and (existing.source != source or existing.session_id != run_id):
                raise BriefError(409, "feedback_changed", "This idea was dismissed elsewhere.")
            if data["dismiss"] and not existing:
                if not option["selectableNow"]:
                    raise BriefError(409, "selection_changed", "This idea is no longer available.")
                record_topic_feedback(ctx.organization, keyword=keyword, source=source, session_id=run_id,
                                      decline_scope="exact")
            elif not data["dismiss"] and existing:
                restore_topic_feedback(existing)
        return Response(status=204)
