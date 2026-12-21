"""Verified MLAI Admin routes for the Socials calendar."""

from rest_framework.response import Response

from . import socials, socials_uploads
from .admin_views import MlaiAdminView

_ERRORS = {
    "conflict": (409, "The schedule changed. Refresh and review this post before editing."),
    "invalid": (400, "Check the post, media, destination and time. Choose 10 minutes to 180 days ahead."),
    "unavailable": (503, "The scheduler is unavailable. Check the account connection."),
    "unverified": (503, "This change is unconfirmed. Check the queue before trying again."),
    "rate_limited": (429, "Too many requests. Check the schedule again in a minute."),
}


class _SocialsView(MlaiAdminView):
    def handle_exception(self, exc):
        if isinstance(exc, socials.CalendarError):
            status, detail = _ERRORS[exc.code]
            return Response({"error": exc.code, "detail": detail}, status=status)
        return super().handle_exception(exc)


class SocialsPostView(_SocialsView):
    """Schedule on a versioned path so old servers cannot silently drop a video."""

    def post(self, request):
        return Response(socials.write(request.user, request.data))


class SocialsUploadView(_SocialsView):
    """Request a short-lived MP4 upload for the selected destination."""

    def post(self, request):
        return Response(socials_uploads.begin(request.user, request.data))


class SocialsUploadCompleteView(_SocialsView):
    """Return the public MP4 address only after storage confirms arrival."""

    def post(self, request):
        return Response(socials_uploads.complete(request.user, request.data))


class SocialsCalendarView(SocialsPostView):
    """Read a calendar period or queue one new post for one destination."""

    def get(self, request):
        params = request.query_params
        return Response(socials.calendar(request.user, params.get("start"), params.get("end"),
                                         include_x=params.get("include_x") == "1"))


class SocialsMoveView(_SocialsView):
    """Move the existing provider job without ever resubmitting content."""

    def post(self, request, post_id):
        return Response(socials.write(request.user, request.data, post_id=post_id))


class SocialsCancelView(_SocialsView):
    """Cancel a future, unchanged job only."""

    def post(self, request, post_id):
        return Response(socials.write(request.user, request.data, post_id=post_id, cancel=True))
