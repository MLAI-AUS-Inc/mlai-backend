"""The addresses the chat app uses to open and change an article, and the page itself."""
from __future__ import annotations

import re
import secrets
from typing import Any, Dict

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.clickjacking import xframe_options_exempt
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from community_chat.my_startup_views import MyStartupAccess

from . import asked, deletion, lease, own_picture, page, publishing, store, website
from .document import NotAnArticle, current_notes
from .edits import NoSuchPart
from .models import Article, ArticleEdit
from .package import as_text
from .publishing import not_ready, package_of

PRESS = re.compile(r"[a-z0-9-]{16,64}")
CHANGED = "Someone else changed this just now."


def _number(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValidationError({"detail": "Reload the article and try again."})
    return value


def _state(article: Article) -> Dict[str, Any]:
    """What the page and the screen around it need beside the words."""
    return {**store.state(article), "version": publishing.version(article), "notReady": not_ready(article)}


def _press(value: Any) -> str:
    if not isinstance(value, str) or not PRESS.fullmatch(value):
        raise ValidationError({"detail": "Reload the article and try again."})
    return value


class _ArticleOf(MyStartupAccess):
    """An article of the chosen startup. Any other one is not found."""

    @property
    def organization(self):
        if self.company is None or self.company.organization_id is None:
            raise NotFound("Startup not found.")
        return self.company.organization

    def article(self, article_id) -> Article:
        return get_object_or_404(publishing.of(self.organization).defer(None).select_related("organization", "run"), pk=article_id)

    @property
    def may_delete(self) -> bool:
        """Only the owner. Someone they invited to write can change every word, and that can be undone."""
        return getattr(self, "startup_context", None) is None

    def describe(self, article: Article) -> Dict[str, Any]:
        """What the screen around the page needs. ``notice`` says why the page doesn't look like their website, if so.

        The page's address has no host: the app asks for it where it asked for this, whatever stands between the two.
        """
        address = lease.issue(article, user=self.request.user, company_id=self.company.pk)
        return {"id": str(article.pk), "title": article.document["title"], "notice": website.notice(article.organization),
                "page": {"url": address.address, "key": address.key},
                "notes": len(current_notes(article.document)), "canDelete": self.may_delete, **_state(article)}


class ArticlesView(_ArticleOf, APIView):
    """Every article of a startup, newest first. How each stands on the website is for publishing to say."""

    def get(self, request):
        return Response({"articles": publishing.listed(self.organization), "canDelete": self.may_delete})


class ArticleView(_ArticleOf, APIView):
    """One article, with a fresh address for its page."""

    def get(self, request, article_id):
        article = self.article(article_id)
        if asked.collect(article):
            article = self.article(article_id)
        return Response(self.describe(article))

    def delete(self, request, article_id):
        article = self.article(article_id)
        try:
            deletion.delete(article)
        except deletion.NotPossible as exc:
            return Response({"detail": str(exc)}, status=409)
        return Response(status=204)


class ArticleCopyView(_ArticleOf, APIView):
    """The article for the clipboard, for a founder who also puts it somewhere else."""

    def get(self, request, article_id):
        return Response(as_text(self.article(article_id).document))


class ArticlePageActionView(_ArticleOf, APIView):
    """Everything the page asks for through the app. A save is small and frequent, so it has a limit of its own."""

    startup_throttle_scope = "founder_article_page"

    def post(self, request, article_id, action):
        article = self.article(article_id)
        return getattr(self, f"_{action}")(article, request.data if isinstance(request.data, dict) else {})

    def _answer(self, article: Article, *, touched=(), whole: bool = False, status: int = 200, **more) -> Response:
        look = website.look_of(article.organization)
        return Response({**page.answer(article.document, state=_state(article), look=look, touched=touched, whole=whole), **more}, status=status)

    def _current(self, article: Article, **more) -> Response:
        return self._answer(self.article(article.pk), whole=True, **more)

    def _edits(self, article: Article, data) -> Response:
        commands = data.get("commands")
        try:
            saved = store.edit(article.pk, commands, number=_number(data.get("number")), press=_press(data.get("press")), user=self.request.user)
        except (store.ChangedElsewhere, NoSuchPart):
            return self._current(article, status=409, detail=CHANGED)
        except NotAnArticle as exc:
            return Response({"detail": str(exc)}, status=400)
        saved.article.organization = article.organization
        return self._answer(saved.article, touched=saved.touched)

    def _step(self, article: Article, data, kind: str) -> Response:
        try:
            saved = store.step(article.pk, kind, press=_press(data.get("press")), user=self.request.user)
        except store.NothingToTakeBack:
            return self._current(article, status=409, detail=f"There is nothing to {kind}.")
        saved.article.organization = article.organization
        return self._answer(saved.article, touched=saved.touched, whole=True)

    def _undo(self, article: Article, data) -> Response:
        return self._step(article, data, ArticleEdit.UNDO)

    def _redo(self, article: Article, data) -> Response:
        return self._step(article, data, ArticleEdit.REDO)

    def _latest(self, article: Article, data) -> Response:
        """The article as it is now: some parts, only what is new since ``number``, or everything. A page names the ``look``
        it has on, the plain one with "". When the website has another one by now, it gets all of itself in that as soon as it
        can ``dress``. ``notice`` is what the app says above it then."""
        if article.working and asked.collect(article):
            article = self.article(article.pk)
        parts, worn, more = data.get("parts"), data.get("look"), {}
        if isinstance(parts, list) and all(isinstance(part, str) for part in parts):
            return self._answer(article, touched=parts[:100])
        if isinstance(worn, str):
            more["renewing"], newest = website.renew_look(article.organization), website.look_of(article.organization)
            more["notice"] = website.notice(article.organization)
            if data.get("dress") is True and newest.name not in ("", worn):
                more.update(page.redrawn(article.document, newest))
        if "page" in more or data.get("number") == article.number:
            return self._answer(article, **more)
        since = store.touched_since(article, data["number"]) if type(data.get("number")) is int else ()
        return self._answer(article, touched=since, whole=True, **more)

    def _ask(self, article: Article, data, kind: str) -> Response:
        part, words = data.get("part"), data.get("words")
        if not isinstance(part, str) or not isinstance(words, str):
            raise ValidationError({"detail": "Say what should change."})
        try:
            asked.start(article, part, kind, words.strip(), press=_press(data.get("press")), user=self.request.user)
        except asked.NotPossible as exc:
            return Response({"detail": str(exc)}, status=exc.status)
        return self._answer(self.article(article.pk), status=202)

    def _change(self, article: Article, data) -> Response:
        return self._ask(article, data, asked.REWRITE)

    def _picture(self, article: Article, data) -> Response:
        """Another picture in place of one, or with ``add`` one more picture after a part. With ``own`` it is the founder's, else it is made."""
        if "own" in data:
            return self._own_picture(article, data)
        return self._ask(article, data, asked.ADD_PICTURE if data.get("add") is True else asked.NEW_PICTURE)

    def _own_picture(self, article: Article, data) -> Response:
        part, own = data.get("part"), data["own"]
        if not isinstance(part, str) or not isinstance(own, dict):
            raise ValidationError({"detail": own_picture.NOT_ONE})
        try:
            saved = own_picture.put_in(article, part, own, add=data.get("add") is True, number=_number(data.get("number")),
                                       press=_press(data.get("press")), user=self.request.user)
        except store.ChangedElsewhere:
            return self._current(article, status=409, detail=CHANGED)
        except NoSuchPart as exc:
            return self._current(article, status=409, detail=str(exc))
        except asked.NotPossible as exc:
            return Response({"detail": str(exc)}, status=exc.status)
        except NotAnArticle as exc:
            return Response({"detail": str(exc)}, status=400)
        saved.article.organization = article.organization
        return self._answer(saved.article, touched=saved.touched)


class ArticlePrepareView(_ArticleOf, APIView):
    """The founder stopped typing. A connected website starts building and checking the real page, so that Publish is quick."""

    def post(self, request, article_id):
        article = self.article(article_id)
        waits = bool(not_ready(article))
        return Response({"check": None if waits else website.start_check(article.organization, package_of(article), request.user)})


@method_decorator(xframe_options_exempt, name="dispatch")
class ArticlePageView(APIView):
    """The page. Its address is the permission: short-lived, for one person and one article."""

    authentication_classes = ()
    permission_classes = ()
    http_method_names = ["get", "head"]

    def get(self, request, token):
        found = lease.redeem(token)
        if found is None:
            response = HttpResponse("<!doctype html><meta charset=utf-8><p>This page has expired. Open the article again.</p>", status=410)
            response["Content-Security-Policy"] = f"default-src 'none'; frame-ancestors {lease.ancestors()}; sandbox"
        else:
            article, key = found
            nonce = secrets.token_urlsafe(18)
            state = {**_state(article), "key": key, "picture_price": asked.picture_price(article.organization), "day": website.live_since(article),
                     "renewing": website.renew_look(article.organization)}
            response = HttpResponse(page.page(article.document, look=website.look_of(article.organization), state=state, nonce=nonce))
            response["Content-Security-Policy"] = page.rules(nonce, ancestors=lease.ancestors())
        response["Cache-Control"] = "private, no-store"
        response["Referrer-Policy"] = "no-referrer"
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Robots-Tag"] = "noindex"
        return response
