"""Compatibility for installed clients that still poll for private token tips."""

from django.conf import settings
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import TokenUsageAccount
from .throttles import CommunityChatScopedThrottle
from .usage_views import ACCOUNT_AUTHENTICATION_CLASSES


class TokenInsightsView(APIView):
    """Always report disabled. Older clients may still withdraw consent."""

    authentication_classes = ACCOUNT_AUTHENTICATION_CLASSES
    permission_classes = [IsAuthenticated]
    throttle_classes = [CommunityChatScopedThrottle]
    community_chat_throttle_scope = "token_usage_insights"

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def get(self, request):
        return Response({
            "enabled": False,
            "timezone": settings.TOKEN_USAGE_LEADERBOARD_TIME_ZONE,
            "report": None,
        })

    def patch(self, request):
        if not isinstance(request.data, dict) or set(request.data) != {"enabled"} or request.data["enabled"] is not False:
            return Response({"error": "Private token tips have been retired."}, status=410)
        # Honour the original opt-out contract for the requesting owner only.
        TokenUsageAccount.objects.filter(user=request.user).update(
            insights_enabled=False, insights_reports={}, updated_at=timezone.now(),
        )
        return Response({"enabled": False})

    def post(self, request):
        return Response({"error": "Private token tips have been retired."}, status=410)
