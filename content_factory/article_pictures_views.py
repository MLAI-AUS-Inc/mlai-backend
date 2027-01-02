"""The screen "Make the pictures look like us": what the pictures in new articles look like, and the founder's choice."""
from rest_framework.response import Response
from rest_framework.views import APIView

from . import article_pictures

NO_STORE = {"Cache-Control": "private, no-store"}


class ArticlePicturesView(APIView):
    """GET how they look. PUT a ``choice``. POST a ``press`` with ``words`` and ``pictures`` for a look of their own, or without both
    and with ``example`` for one picture in the look that counts now. Each answers with the whole screen."""

    def _answer(self, request, act=None):
        from .founder_improvements import may_edit
        from .vibe_marketing_views import _resolve_context_or_response

        context, error = _resolve_context_or_response(request, require_domain=False)
        if error:
            return error
        organization = context.organization
        if not article_pictures.on(organization):
            return Response({"detail": "This isn't available for your startup yet."}, status=404, headers=NO_STORE)
        can_edit = may_edit(request.user, organization)
        if act and not can_edit:
            return Response({"detail": "Ask the owner of this startup to change this."}, status=403, headers=NO_STORE)
        try:
            if act:
                act(organization)
        except article_pictures.NotPossible as exc:
            return Response({"detail": str(exc)}, status=exc.status, headers=NO_STORE)
        return Response(article_pictures.screen(organization, can_edit=can_edit), headers=NO_STORE)

    def get(self, request):
        return self._answer(request)

    def put(self, request):
        return self._answer(request, lambda organization: article_pictures.choose(organization, request.data.get("choice")))

    def post(self, request):
        said = request.data
        if said.get("example") is True:
            return self._answer(request, lambda organization: article_pictures.example(organization, press=said.get("press")))
        return self._answer(request, lambda organization: article_pictures.wish(
            organization, press=said.get("press"), words=said.get("words"), pictures=said.get("pictures") or []))
