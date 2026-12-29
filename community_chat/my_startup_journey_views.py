"""P1 founder journey endpoints on the My startup facade (IF-P1-03, IF-P1-05, IF-P1-09).

Every view is scoped by :class:`MyStartupAccess` (an owned company only, else
404) and answers 404 while its flag is off, so a flags-off deploy changes
nothing. Error bodies carry ``detail`` and ``reason`` only.
"""
from django.http import HttpResponseNotModified
from rest_framework.response import Response
from rest_framework.views import APIView

from content_factory import content_first_article as first_articles
from content_factory import founder_journey as journeys

from .my_startup_views import MyStartupAccess

NOT_FOUND = {"detail": "Not found."}


def _not_found():
    return Response(NOT_FOUND, status=404)


class _JourneyAccess(MyStartupAccess, APIView):
    """A startup whose first steps were taken long ago may have no organisation yet. The journey is kept on one."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not self.company.organization_id:
            from founder_tools.services import ensure_company_organization
            ensure_company_organization(self.company)


class FounderJourneyView(MyStartupAccess, APIView):
    """GET the server-owned founder journey, with an ETag and 304 on a match."""
    passive_session_read = True

    startup_read_bucket = "poll"

    def get(self, request):
        company = self.company
        from content_factory.founder_setup_state import requested
        if not company.organization_id and request.query_params.get("runId"):
            return _not_found()
        payload = journeys.project_founder_journey(company.organization, user=request.user, company=company,
            run_id=request.query_params.get("runId"), include_setup=requested(request.query_params.get("setup")),
            onboarding=request.query_params.get("onboarding") == "3",
            passive=request.query_params.get("dashboard") == "1",
            include_directory=request.query_params.get("directory") == "1")
        etag = payload["etag"]
        if journeys.matches_if_none_match(request.headers.get("If-None-Match"), etag):
            response = HttpResponseNotModified()
        else:
            response = Response(payload)
        response["ETag"] = f'"{etag}"'
        return response


class _FirstArticleAccess(_JourneyAccess):
    def _context(self):
        from founder_tools.services import FounderCompanyContext, get_or_create_founder_profile as founder_profile
        company = self.company
        return FounderCompanyContext(profile=founder_profile(self.request.user), company=company, organization=company.organization)

    def _applies(self):
        return first_articles.applies(self.company.organization)

    @staticmethod
    def _refused(refusal):
        return Response(refusal.body(), status=refusal.status)


class FirstArticleCardView(_FirstArticleAccess):
    """GET the "Your first article" card. Never dispatches work."""

    startup_read_bucket = "read"

    def get(self, request):
        if not self._applies():
            return _not_found()
        return Response(first_articles.card_payload(self._context(), request.user,
            include_profile_intake=request.query_params.get("profile_intake") == "1"))


class FirstArticleProfileIntakeView(_FirstArticleAccess):
    """Save the founder's missing article facts and return their refreshed card."""

    def post(self, request):
        from content_factory.article_profile_intake import save
        if not self._applies():
            return _not_found()
        try:
            return Response(save(self._context(), request.user, request.data))
        except first_articles.FirstArticleRefusal as refusal:
            return self._refused(refusal)


class FirstArticleStartView(_FirstArticleAccess):
    """POST the one press: save edits, approve the audience, start a copy-ready article."""

    def post(self, request):
        if not self._applies():
            return _not_found()
        try:
            status, body = first_articles.start_first_article(self._context(), request.user, request.data,
                idempotency_key=request.headers.get('Idempotency-Key'))
        except first_articles.FirstArticleRefusal as refusal:
            return self._refused(refusal)
        return Response(body, status=status)


class FirstArticleSwitchTopicView(_FirstArticleAccess):
    """POST: replace a slow free first-article run with a new topic (attempt 2)."""

    def post(self, request):
        if not self._applies():
            return _not_found()
        try:
            status, body = first_articles.switch_topic(self._context(), request.user, request.data,
                idempotency_key=request.headers.get('Idempotency-Key'))
        except first_articles.FirstArticleRefusal as refusal:
            return self._refused(refusal)
        return Response(body, status=status)
