"""What the web app, the desktop app and the phone ask about a founder's website."""
from __future__ import annotations

from typing import Any, Dict, List
from uuid import UUID

from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from community_chat.my_startup_views import MyStartupAccess

from . import publishing


class PublishingView(MyStartupAccess, APIView):
    """GET: where the startup's articles stand on its website, or only the ones named in ``article``. An empty one names none,
    which leaves the articles page.
    POST: publish these versions. The answer is the same, and a press that can't be taken also says why."""

    startup_read_bucket = "poll"

    def get(self, request):
        named = request.query_params.getlist("article")
        return Response(self._read([_article(each) for each in named if each] if named else None))

    def post(self, request):
        articles, page = _versions(request.data.get("articles")), request.data.get("articlesPage") or ""
        if not isinstance(page, str) or not articles and not page:
            raise ValidationError({"detail": "Say what to publish."})
        names = [each["id"] for each in articles]
        try:
            publishing.press(self._organization(), request.user, articles=articles, articles_page=page)
        except publishing.CantPublish as why:
            return Response({**self._read(names), "detail": why.words}, status=why.status)
        return Response(self._read(names), status=202)

    def _organization(self):
        if self.company.organization is None:
            raise NotFound("Startup not found.")
        return self.company.organization

    def _read(self, only) -> Dict[str, Any]:
        return publishing.read(self._organization(), self.request.user, only=only)


def _article(value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise ValidationError({"detail": "Choose an article."}) from None


def _versions(value: Any) -> List[Dict[str, str]]:
    if not isinstance(value or [], list) or not all(isinstance(each, dict) and isinstance(each.get("version"), str) for each in value or []):
        raise ValidationError({"detail": "Say which version of each article to publish."})
    return [{"id": _article(each.get("id")), "version": each["version"]} for each in value or []]
