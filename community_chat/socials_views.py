"""Verified MLAI Admin routes for the Socials calendar."""

from rest_framework.response import Response

from startup_updates.mcp.config import availability, socials_url

from . import socials, socials_uploads
from .admin_views import MlaiAdminView


class _SocialsView(MlaiAdminView):
    def handle_exception(self, exc):
        if isinstance(exc, socials.CalendarError):
            status, detail = socials.ERRORS[exc.code]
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
        result = socials.calendar(request.user, params.get("start"), params.get("end"),
                                  include_x=params.get("include_x") == "1",
                                  include_youtube=params.get("include_youtube") == "1")
        # Old servers and read-only viewers should not offer a connection.
        if any(account["can_publish"] for account in result["accounts"]) and availability(socials_url())[0]:
            result["socials_mcp_url"] = socials_url()
        return Response(result)


class SocialsMoveView(_SocialsView):
    """Move the existing provider job without ever resubmitting content."""

    def post(self, request, post_id):
        return Response(socials.write(request.user, request.data, post_id=post_id))


class SocialsCancelView(_SocialsView):
    """Cancel a future, unchanged job only."""

    def post(self, request, post_id):
        return Response(socials.write(request.user, request.data, post_id=post_id, cancel=True))
