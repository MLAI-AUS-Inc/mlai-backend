"""Addresses of the My startup pages from before December 2026.

Apps that were installed before then still ask for them. The pages are gone, so each address gets the same plain answer.
Take this file and its lines in the address lists out on 1 July 2027.
"""
from django.urls import path
from rest_framework.response import Response
from rest_framework.views import APIView

WORDS = "This part of My startup works in the newest version of MLAI Chat. Update the app to use it."


def update_the_app():
    return Response({"detail": WORDS, "code": "update_app"}, status=409)


class OlderPageView(APIView):
    def _answer(self, request, *args, **kwargs):
        return update_the_app()

    get = post = put = patch = delete = _answer


def older(*addresses):
    return [path(address, OlderPageView.as_view()) for address in addresses]


#: What stands below ``vibe-marketing/``. The last line catches what no other line of a run took, so it comes last.
MARKETING = older(
    "website-metrics", "website-metrics/",
    "scan", "scan/",
    "article-system-setup", "article-system-setup/",
    "article-setup/<path:rest>",
    "daily/replay", "daily/replay/",
    "github/<path:rest>",
    "notifications/automation", "notifications/automation/<path:rest>",
    "notifications/channels/delivery", "notifications/channels/delivery/",
    "website-connection", "website-connection/<path:rest>",
    "runs/<str:run_id>/<path:rest>",
)
