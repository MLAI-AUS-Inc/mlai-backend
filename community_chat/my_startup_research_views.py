"""Private working briefs and read-only topic history for Chat accounts."""
from django.conf import settings
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from content_factory.article_briefs import BriefError, article_brief_service
from founder_tools.services import FounderCompanyContext

from .my_startup_views import MyStartupAccess


class _ResearchAccess(MyStartupAccess, APIView):
    parser_classes = (JSONParser,)
    # An offer destination is part of the reviewed content, never a Chat redirect.
    rewrite_startup_links = False
    allow_receipt_recovery = False

    def check_permissions(self, request):
        super().check_permissions(request)
        if not settings.MY_STARTUP_ARTICLE_BRIEFS_ENABLED and not self.allow_receipt_recovery:
            raise NotFound()
        # Require a single explicit company in the query, even for writes.
        # Reject lists and duplicate scope hints before the legacy access mixin
        # reads the body as a mapping.
        query = request.query_params
        if set(query) != {"company_id"} or len(query.getlist("company_id")) != 1 or not query["company_id"]:
            raise ValidationError({"companyId": "Choose one startup."})
        if not isinstance(request.data, dict) or (request.method in ("GET", "HEAD") and request.data):
            raise ValidationError({"detail": "Check the request body."})

    def context(self):
        if self.company.organization_id is None:
            raise NotFound()
        if getattr(self, "startup_context", None):
            return self.startup_context
        from founder_tools.models import VibeRaisingProfile
        return FounderCompanyContext(
            profile=VibeRaisingProfile.objects.filter(user=self.request.user).first(),
            company=self.company,
            organization=self.company.organization,
        )

    def handle_exception(self, exc):
        if isinstance(exc, BriefError):
            return Response({"version": 1, **exc.payload}, status=exc.status)
        return super().handle_exception(exc)

    def service(self):
        return article_brief_service(self.context(), self.request.user)

    @staticmethod
    def body(request, *fields):
        data = request.data
        if set(data) != {"version", *fields} or type(data["version"]) is not int or data["version"] != 1:
            raise ValidationError({"detail": "Check the brief version and fields."})
        return data


class ArticleBriefsView(_ResearchAccess):
    """Open the author's saved briefs or start one, without ordering work."""

    def get(self, request):
        return Response({"version": 1, "briefs": self.service().list()})

    def post(self, request):
        body = self.body(request, "changes")
        brief, created = self.service().create(request.headers.get("Idempotency-Key"), body["changes"])
        return Response({"version": 1, "brief": brief}, status=201 if created else 200)


class ArticleBriefView(_ResearchAccess):
    """A device must name the revision it saw before it can save or discard."""

    def get(self, request, brief_id):
        return Response({"version": 1, "brief": self.service().read(brief_id)})

    def patch(self, request, brief_id):
        body = self.body(request, "expectedRevision", "changes")
        brief = self.service().save(brief_id, body["expectedRevision"], body["changes"])
        return Response({"version": 1, "brief": brief})

    def delete(self, request, brief_id):
        body = self.body(request, "expectedRevision")
        receipt = self.service().discard(brief_id, body["expectedRevision"])
        return Response({"version": 1, "discarded": receipt})


class ArticleResearchView(_ResearchAccess):
    """Open exactly the requested discovery run, without refreshing or buying it."""

    def get(self, request, run_id):
        from content_factory.research_history import research_run
        history = research_run(self.context(), run_id)
        if history is None:
            raise NotFound()
        return Response({"version": 1, "research": history})
