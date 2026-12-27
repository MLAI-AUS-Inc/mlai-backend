"""MLAI Wrapped member and admin endpoints. Identity always comes from the session.

Shapes are documented in ``docs/community-chat-wrapped.md``.
"""

from django.http import HttpResponse
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import wrapped
from .admin_access import AdminError
from .admin_views import MlaiAdminView
from .authentication import CommunityChatAccountAuthentication
from .throttles import CommunityChatScopedThrottle

TRUE, FALSE = ("true", "1"), ("false", "0", "")


def _flag(value, *, default=None):
    """Read a tick from JSON or a form field. Anything unclear is not a yes."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    return True if text in TRUE else False if text in FALSE else None


def _body(request):
    return request.data if isinstance(request.data, dict) else {}


def _answer(exc):
    return Response({"error": exc.code, "detail": exc.detail, **exc.extra}, status=exc.status)


def _storage_failure(exc):
    from google.api_core.exceptions import GoogleAPIError
    from google.auth.exceptions import GoogleAuthError

    if isinstance(exc, (GoogleAPIError, GoogleAuthError, OSError)):
        return Response(
            {"error": "storage_unavailable", "detail": "Media storage is unavailable. Please try again."}, status=503,
        )
    return None


class WrappedMemberView(APIView):
    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (CommunityChatScopedThrottle,)
    parser_classes = (JSONParser,)

    @property
    def community_chat_throttle_scope(self):
        """Polling and writes spend separate per-account budgets."""
        read = self.request.method in ("GET", "HEAD", "OPTIONS")
        return "community_chat_wrapped" if read else "community_chat_wrapped_write"

    def client(self):
        return {
            "client_id": str(getattr(self.request, "community_chat_client_id", "") or ""),
            "platform": str(getattr(self.request, "community_chat_platform", "") or ""),
        }

    def handle_exception(self, exc):
        if isinstance(exc, wrapped.WrappedError):
            return _answer(exc)
        return _storage_failure(exc) or super().handle_exception(exc)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response


class WrappedView(WrappedMemberView):
    """``wrapped/``: the member's status (GET) and withdrawal (DELETE)."""

    def get(self, request):
        return Response(wrapped.status(request.user))

    def delete(self, request):
        row = wrapped.withdraw(request.user, **self.client())
        return Response(wrapped.status(request.user, row, load=False))


class WrappedStartView(WrappedMemberView):
    """``wrapped/start/``: opt in with a photo, or send another one."""

    parser_classes = (MultiPartParser, FormParser)

    def post(self, request):
        data = request.data
        row = wrapped.start(
            request.user,
            photo=request.FILES.get("photo"),
            consent_version=str(data.get("consent_version") or ""),
            photo_match=_flag(data.get("consent_photo_match")),
            pixel_character=_flag(data.get("consent_pixel_character"), default=False),
            **self.client(),
        )
        return Response(wrapped.status(request.user, row), status=201)


class WrappedConfirmView(WrappedMemberView):
    """``wrapped/confirm/``: the "Is this you?" answers, the photos to leave out, and "make it"."""

    def post(self, request):
        body = _body(request)
        wrapped.confirm(
            request.user, people=body.get("people", []), exclude_photos=body.get("exclude_photos", []),
            make=_flag(body.get("make"), default=False),
        )
        return Response(wrapped.status(request.user))


class WrappedShareView(WrappedMemberView):
    """``wrapped/share/``: turn the public link on or off."""

    def post(self, request):
        row = wrapped.share(request.user, public=_body(request).get("public"))
        return Response(wrapped.status(request.user, row))


class WrappedPhotoView(WrappedMemberView):
    """``wrapped/photos/<n>/``: one picture of the confirm step, fetched from media-intel for the member."""

    def get(self, request, number):
        data, content_type = wrapped.thumbnail(request.user, number)
        response = HttpResponse(data, content_type=content_type)
        response["X-Content-Type-Options"] = "nosniff"
        return response


class WrappedAdminView(MlaiAdminView):
    """The Admin gate, narrowed to the operators who may see a member's photo."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not wrapped.is_operator(request.user):
            raise AdminError()

    def handle_exception(self, exc):
        if isinstance(exc, wrapped.WrappedError):
            return _answer(exc)
        return _storage_failure(exc) or super().handle_exception(exc)


class AdminWrappedListView(WrappedAdminView):
    def get(self, request):
        params = request.query_params
        try:
            limit = int(params.get("limit", 50))
            for_year = int(params["year"]) if params.get("year") else None
        except ValueError:
            raise wrapped._invalid("limit and year must be whole numbers.") from None
        if not 1 <= limit <= 100:
            raise wrapped._invalid("limit must be between 1 and 100.")
        return Response(wrapped.admin_list(
            states=params.getlist("state"), for_year=for_year, limit=limit, after=params.get("after") or None,
        ))


class AdminWrappedDetailView(WrappedAdminView):
    def get(self, request, request_id):
        return Response(wrapped.admin_detail(request_id))


class AdminWrappedSelfieView(WrappedAdminView):
    def get(self, request, request_id):
        return Response(wrapped.selfie_link(request.user, request_id))


class AdminWrappedUploadView(WrappedAdminView):
    def post(self, request, request_id):
        return Response(wrapped.begin_upload(request.user, request_id, _body(request)))


class AdminWrappedUploadCompleteView(WrappedAdminView):
    def post(self, request, request_id):
        row = wrapped.complete_upload(request.user, request_id, _body(request).get("upload"))
        return Response({"request": wrapped.admin_request(row)})


class AdminWrappedStateView(WrappedAdminView):
    def post(self, request, request_id):
        body = _body(request)
        row = wrapped.set_state(
            request.user, request_id, state=body.get("state"),
            code=body.get("code", ""), message=body.get("message", ""),
        )
        return Response({"request": wrapped.admin_request(row)})
