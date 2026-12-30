"""What the web app, the desktop app and the phone ask about a founder's website."""
from __future__ import annotations

from typing import Any, Dict, List
from uuid import UUID

from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from community_chat.my_startup_views import MyStartupAccess

from . import access, authority, connecting, directory, github_actions, github_screen, leaving, publishing, repositories, shown_website


class _Founder(MyStartupAccess, APIView):
    startup_read_bucket = "poll"

    def _organization(self):
        if self.company.organization is None:
            raise NotFound("Startup not found.")
        return self.company.organization

    def _with_directory(self, answer, *, only=None):
        if (self.request.query_params.get("directory") == "1" or isinstance(self, DirectoryView)
                or self.request.method == "POST" and "directoryRevision" in self.request.data):
            value = directory.read(self._organization(), self.request.user, self.company, only=only)
            if value is not None:
                answer["directory"] = value
                answer["directoryRevision"] = value["revision"]
        return answer


class DirectoryView(_Founder):
    """Private website decisions. Visitor-only verification is available to current publishers."""

    def post(self, request):
        try:
            receipt = directory.decide(self._organization(), request.user, self.company, request.data)
        except (publishing.CantPublish, connecting.CantConnect) as why:
            return Response(self._with_directory({"detail": why.words}), status=why.status)
        return Response(self._with_directory({"receipt": receipt}), status=receipt["status"])


class WebsiteView(_Founder):
    """GET: where the startup's website stands, what we found there, and what to press.
    POST: another go, with what the founder says about it: which ``repository`` it is in, its ``folder``, its ``branch``, its
    ``address``, or in a ``note`` what isn't right. The answer is the same, and a press that can't be taken also says why."""

    def get(self, request):
        return Response(self._read())

    def post(self, request):
        versioned = any(name in request.data for name in github_actions.ENVELOPE)
        action = github_actions.command if versioned else github_actions.legacy
        try:
            status = action(self._organization(), request.user, self.company.pk, request.data)
        except connecting.CantConnect as why:
            if why.status == 403:
                return Response({"detail": why.words, "code": "permission_denied"}, status=403)
            return Response({**self._read(versioned), "detail": why.words, "code": why.code}, status=why.status)
        except access.Unavailable:
            return Response({"detail": repositories.AWAY, "code": "github_unavailable"}, status=503)
        return Response(self._read(versioned), status=status)

    def _read(self, versioned=False) -> Dict[str, Any]:
        org, user = self._organization(), self.request.user
        may = getattr(self, "startup_context", None) is None and authority.may_manage(org, user, self.company.pk)
        website = publishing.Website(org, older=True)
        screen = shown_website.read(org, user, may=may, company_id=self.company.pk, website=website)
        if versioned or (self.request.query_params.get("github") == "1" and authority.protected(website.connection)):
            screen = github_screen.extend(screen, org, user, self.company.pk, website=website,
                                        article=self.request.query_params.get("article"))
            if "directory" in screen:
                screen["githubDestination"] = screen["directory"]
        return self._with_directory(screen)


class RepositoriesView(_Founder):
    """GET: the repositories to choose from, likeliest first, and what helps who doesn't find theirs."""

    startup_read_bucket = "read"

    def get(self, request):
        try:
            return Response(repositories.read(self._organization(), request.user, company_id=self.company.pk,
                                              github=authority.enabled() and request.query_params.get("github") == "1"))
        except connecting.CantConnect as why:
            return Response({"detail": why.words, "code": why.code}, status=why.status)
        except access.Unavailable:
            return Response({"detail": repositories.AWAY, "code": "github_unavailable"}, status=503)


class GitHubView(_Founder):
    """POST: the way to GitHub, once, for this founder and this startup. They let us in there. With ``existing_installation``
    they only sign in, which is enough where MLAI is installed already. ``returnTo`` names the app they come from, when that
    is not the website."""

    def post(self, request):
        from community_chat.startups.connections import ConnectView

        self._organization()
        handoff = ConnectView()
        handoff.company = self.company
        handoff.website_setup = True
        return handoff.post(request, "github")


class PublishingView(_Founder):
    """GET: where the startup's articles stand on its website, or only the ones named in ``article``. An empty one names none,
    which leaves the articles page.
    POST: publish these versions. The answer is the same, and a press that can't be taken also says why."""

    def get(self, request):
        named = request.query_params.getlist("article")
        return Response(self._read([_article(each) for each in named if each] if named else None))

    def post(self, request):
        if "directoryRevision" in request.data and (not isinstance(request.data.get("articles"), list)
                or not isinstance(request.data.get("articlesPage", ""), str) or not isinstance(request.data.get("day", ""), str)):
            raise ValidationError({"detail": "Review exactly which pages to publish."})
        articles, page = _versions(request.data.get("articles")), request.data.get("articlesPage") or ""
        if not isinstance(page, str) or not articles and not page:
            raise ValidationError({"detail": "Say what to publish."})
        names, day = [each["id"] for each in articles], request.data.get("day")
        try:
            receipt = publishing.press(self._organization(), request.user, articles=articles, articles_page=page,
                                        day=day if isinstance(day, str) else "", company=self.company, body=request.data,
                                        directory_revision=request.data.get("directoryRevision", ""))
        except publishing.CantPublish as why:
            return Response({**self._read(names), "detail": why.words, "code": why.code}, status=why.status)
        return Response({**self._read(names), **({"receipt": receipt} if receipt else {})}, status=202)

    def _read(self, only) -> Dict[str, Any]:
        answer = publishing.read(self._organization(), self.request.user, only=only, directory=(
            self.request.query_params.get("directory") == "1" or "directoryRevision" in self.request.data))
        return self._with_directory(answer, only=only)


class LeavingView(_Founder):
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
            leaving.press(self._organization(), request.user, does=does, article=_article(article) if article else "", pages=pages,
                          scope=request.data.get("scope", ""))
        except leaving.CantLeave as why:
            return Response({**self._read(article), "detail": why.words, "code": why.code}, status=why.status)
        return Response(self._read(article), status=202)

    def _read(self, article: Any) -> Dict[str, Any]:
        return leaving.read(self._organization(), self.request.user, article=_article(article) if article else "")


class ByHandView(_Founder):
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
    if any("review" in each and (not isinstance(each["review"], str) or len(each["review"]) > 4096) for each in value or []):
        raise ValidationError({"detail": "Review your article again before publishing."})
    return [{"id": _article(each.get("id")), "version": each["version"], **({"review": each["review"]} if "review" in each else {})}
            for each in value or []]
