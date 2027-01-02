"""Which topics of a search are used up, by the very rule that the page applies to its results.

The search compared exact words on its own, and knew nothing of topics that an article covers in other words. So it
delivered ideas that the page then marked as covered, and a founder could search again and again without getting one
idea that they could use.
"""
from __future__ import annotations

from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import HasRooApiKey
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from .island_research import topic_research_by_founder
from .research_history import _availability
from .reviewed_library import articles_behind

LIMIT = 1000        # Topics in one question. A search looks at a few hundred.
_TEXT = 500


def used_up(organization, topics, *, asked) -> list[dict]:
    """The topics that can't be written about now: their index, why, and the title of the article that covers them."""
    rows = _availability(organization, [{"query": topic["keyword"], "title": topic.get("title") or topic["keyword"],
                                         "reason": ""} for topic in topics], now=timezone.now(), asked=asked)
    used = [(index, row) for index, row in enumerate(rows) if not row["selectableNow"]]
    covered = [row["covered"].record for _, row in used if row["reason"] == "already_covered" and row["covered"]]
    titles = iter(articles_behind(organization, covered) if covered else ())
    return [{"index": index, "reason": row["reason"], "article": (next(titles) or {}).get("title")
             if row["reason"] == "already_covered" and row["covered"] else None} for index, row in used]


def _topics(value):
    if not isinstance(value, list) or len(value) > LIMIT:
        return None
    topics = []
    for item in value:
        keyword, title = (item.get("keyword"), item.get("title")) if isinstance(item, dict) else (None, None)
        if not isinstance(keyword, str) or not keyword.strip() or not isinstance(title, (str, type(None))):
            return None
        topics.append({"keyword": keyword[:_TEXT], "title": (title or "")[:_TEXT]})
    return topics


class SEOUsedTopicsView(APIView):
    """POST /api/seo/topics/used-up/ {"domain", "run_id", "client_request_id", "topics": [{"keyword", "title"}]}

    The run says whose search it is: an old skip only counts in a search that no founder asked for.
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        topics = _topics(data.get("topics"))
        if topics is None:
            return Response({"error": f"topics must be a list of up to {LIMIT} keywords with their titles."},
                            status=status.HTTP_400_BAD_REQUEST)
        organization = Organization.objects.filter(domain=str(data.get("domain") or "")).first()
        if organization is None:
            return Response({"error": "Organization not found"}, status=status.HTTP_404_NOT_FOUND)
        runs = ContentFactoryRun.objects.filter(organization=organization, workflow="auto_discovery")
        # The first report of a run can come before our own row knows the worker's name for it.
        run = (runs.filter(run_id=str(data.get("run_id") or "")).first()
               or data.get("client_request_id") and runs.filter(
                   run_request__client_request_id=str(data["client_request_id"])).order_by("-pk").first())
        return Response({"used_up": used_up(organization, topics, asked=bool(run and topic_research_by_founder(run)))})
