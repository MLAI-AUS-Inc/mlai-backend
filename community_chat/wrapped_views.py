"""MLAI Wrapped member and admin endpoints. Identity always comes from the session.

Shapes are documented in ``docs/community-chat-wrapped.md``.
"""

from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import wrapped, wrapped_capture, wrapped_upload
from .admin_access import AdminError
from .admin_views import MlaiAdminView
from .authentication import CommunityChatAccountAuthentication
from .throttles import CommunityChatScopedThrottle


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
    """Reject old apps without parsing or retaining the multipart body."""

    def post(self, request):
        raise wrapped.WrappedError(
            "live_capture_required", "Update MLAI Chat or open Chat on the web to make your Wrapped.", 410,
        )


class WrappedCaptureView(WrappedMemberView):
    """Start a short-lived guided check on a camera-equipped device."""

    def post(self, request):
        grant = wrapped_capture.issue(request.user, request.auth, _body(request))
        return Response(grant, status=201)

    def delete(self, request):
        wrapped_capture.revoke(request.user.pk)
        return Response(status=204)


class WrappedUploadView(WrappedMemberView):
    """``wrapped/upload/``: temporary. Start from one uploaded selfie, with no camera check.

    Shares the write throttle. The photo stays in memory and is never written anywhere.
    """

    parser_classes = (MultiPartParser,)

    def post(self, request):
        wrapped_upload.check_body(request)
        # Never spool the photo to a temporary file, whatever its size.
        request.upload_handlers = [wrapped_upload.InMemoryUploadHandler(request)]
        row = wrapped_upload.submit(request.user, request.POST, request.FILES, **self.client())
        return Response(wrapped.status(request.user, row), status=201)


class WrappedConfirmView(WrappedMemberView):
    """Old clients cannot override automatic matching or start another render."""

    def post(self, request):
        raise wrapped.WrappedError("automatic_wrapped", "Wrapped now starts after your camera check.", 410)


class WrappedShareView(WrappedMemberView):
    """``wrapped/share/``: turn the public link on or off."""

    def post(self, request):
        row = wrapped.share(request.user, public=_body(request).get("public"))
        return Response(wrapped.status(request.user, row))


class WrappedPhotoView(WrappedMemberView):
    """Never expose event photos or candidate faces through the old gallery."""

    def get(self, request, number):
        raise wrapped.WrappedError("photo_not_found", "This photo isn’t available.", 404)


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


class AdminWrappedRooNotifyView(WrappedAdminView):
    """Roo's "your Wrapped is ready" DM (``wrapped_roo_notify``). A dry run unless the body says ``"send": true``."""

    # One request does at most this much sending; the rest is reported as deferred for the next press.
    BUDGET_SECONDS = 20
    LIMIT = 10

    def post(self, request):
        from . import wrapped_roo_notify as notify

        body = _body(request)
        send, emails, year = body.get("send", False), body.get("emails", []), body.get("year")
        if type(send) is not bool:
            raise wrapped._invalid("send must be true or false.")
        if not isinstance(emails, list) or len(emails) > 100 or not all(isinstance(e, str) for e in emails):
            raise wrapped._invalid("emails must be a list of at most 100 email addresses.")
        if year is not None and (type(year) is not int or not 2025 <= year <= 2100):
            raise wrapped._invalid("year must be a whole number from 2025.")
        try:
            result = notify.run(year=year, emails=emails, send=send, limit=self.LIMIT, actor=request.user,
                                budget_seconds=self.BUDGET_SECONDS)
        except notify.NotifyError as error:
            return Response({"error": error.code, "detail": error.detail}, status=error.status)
        return Response(result)
