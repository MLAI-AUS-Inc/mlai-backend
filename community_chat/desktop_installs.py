"""Daily heartbeat from the MLAI Chat desktop app: platform, chip and version.

The desktop app posts once a day while a member is signed in, so staff can see
how many members actively use each build (Django admin, Desktop installs). The
row is keyed by the account session's installation id and attributed to the
signed-in member. Anything outside the fixed vocabulary is rejected.
"""

import json
import re
from datetime import timedelta

from django.db.models import Count
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .authentication import CommunityChatOnboardingAuthentication
from .client_events import ClientEventsCallerThrottle, ClientEventsIpThrottle
from .desktop_install_models import DesktopInstall


INVALID_HEARTBEAT = {"error": "invalid_desktop_heartbeat"}
MAX_BODY_BYTES = 1024
ACTIVE_WINDOW = timedelta(days=30)

OPERATING_SYSTEMS = frozenset({"macos", "windows", "linux"})
ARCHITECTURES = frozenset({"aarch64", "x86_64"})
_APP_VERSION = re.compile(r"[A-Za-z0-9._+-]{1,40}")
_FIELDS = frozenset({"os", "arch", "app_version"})


def _validated(body):
    if not isinstance(body, dict) or set(body) != _FIELDS:
        raise ValueError("invalid heartbeat")
    os_name, arch, version = body["os"], body["arch"], body["app_version"]
    if os_name not in OPERATING_SYSTEMS or arch not in ARCHITECTURES:
        raise ValueError("invalid platform")
    if not isinstance(version, str) or not _APP_VERSION.fullmatch(version):
        raise ValueError("invalid version")
    return {"os": os_name, "arch": arch, "app_version": version}


def active_build_summary(now=None, window=ACTIVE_WINDOW):
    """Active members and installs per build seen within ``window``."""
    since = (now or timezone.now()) - window
    return list(
        DesktopInstall.objects.filter(last_seen_at__gte=since)
        .values("os", "arch", "app_version")
        .annotate(members=Count("user", distinct=True), installs=Count("id"))
        .order_by("-members", "os", "arch", "-app_version")
    )


class DesktopHeartbeatView(APIView):
    """Record that this desktop installation is in use, and on which build."""

    authentication_classes = [CommunityChatOnboardingAuthentication]
    permission_classes = [IsAuthenticated]
    throttle_classes = [ClientEventsIpThrottle, ClientEventsCallerThrottle]

    def post(self, request):
        content_type = str(request.content_type or "").split(";", 1)[0].strip().lower()
        raw = request.body
        if content_type != "application/json" or len(raw) > MAX_BODY_BYTES:
            return Response(INVALID_HEARTBEAT, status=status.HTTP_400_BAD_REQUEST)
        installation_id = getattr(request, "community_chat_installation_id", None)
        if installation_id is None:
            return Response(INVALID_HEARTBEAT, status=status.HTTP_400_BAD_REQUEST)
        try:
            fields = _validated(json.loads(raw))
        except (ValueError, RecursionError):
            return Response(INVALID_HEARTBEAT, status=status.HTTP_400_BAD_REQUEST)
        DesktopInstall.objects.update_or_create(
            installation_id=installation_id,
            defaults={**fields, "user": request.user, "last_seen_at": timezone.now()},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)
