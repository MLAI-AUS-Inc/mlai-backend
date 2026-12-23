"""What the web app, the desktop app and the phone ask about a founder's website."""
from __future__ import annotations

from typing import Any, Dict, List
from uuid import UUID

from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from community_chat.my_startup_views import MyStartupAccess

from . import leaving, publishing


class _OfOneStartup(MyStartupAccess, APIView):
    startup_read_bucket = "poll"

    def _organization(self):
        if self.company.organization is None:
            raise NotFound("Startup not found.")
        return self.company.organization


class PublishingView(_OfOneStartup):
    """GET: where the startup's articles stand on its website, or only the ones named in ``article``.
    POST: publish these versions. The answer is the same, and a press that can't be taken also says why."""

    def get(self, request):
        return Response(self._read([_article(each) for each in request.query_params.getlist("article")] or None))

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

    def _read(self, only) -> Dict[str, Any]:
        return publishing.read(self._organization(), self.request.user, only=only)


class LeavingView(_OfOneStartup):
    """GET: the ways out of a startup's website, or of one ``article``, with the pages that stop working, and how far the
    last press is. POST: take one of them. The answer is the same, and a press that can't be taken also says why."""

    def get(self, request):
        return Response(self._read(request.query_params.get("article")))

    def post(self, request):
        does, article, pages = (request.data.get(name) for name in ("does", "article", "pages"))
        if does not in leaving.PRESSES or does == leaving.REMOVE_ARTICLE and not article:
            raise ValidationError({"detail": "Say what to take off."})
        if does != leaving.STAY and type(pages) is not int:
            raise ValidationError({"detail": "Say how many pages will stop working."})
        try:
            leaving.press(self._organization(), request.user, does=does, article=_article(article) if article else "", pages=pages)
        except leaving.CantLeave as why:
            return Response({**self._read(article), "detail": why.words}, status=why.status)
        return Response(self._read(article), status=202)

    def _read(self, article: Any) -> Dict[str, Any]:
        return leaving.read(self._organization(), self.request.user, article=_article(article) if article else "")


class ByHandView(_OfOneStartup):
    """GET: how the owner takes everything of ours out of their code without us, as text to read, copy or save."""

    def get(self, request):
        try:
            text = leaving.by_hand(self._organization(), request.user)
        except leaving.CantLeave as why:
            return Response({"detail": why.words}, status=why.status)
        if not text:
            raise NotFound("Nothing from MLAI is in your website's code.")
        return Response({"name": "take-out-mlai.md", "text": text})


def _article(value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise ValidationError({"detail": "Choose an article."}) from None


def _versions(value: Any) -> List[Dict[str, str]]:
    if not isinstance(value or [], list) or not all(isinstance(each, dict) and isinstance(each.get("version"), str) for each in value or []):
        raise ValidationError({"detail": "Say which version of each article to publish."})
    return [{"id": _article(each.get("id")), "version": each["version"]} for each in value or []]
