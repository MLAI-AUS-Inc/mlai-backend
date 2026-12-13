"""Chat account operations for the community theme programme."""

from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from roo.permissions import IdempotencyConflictError

from .admin_views import MlaiAdminView
from .authentication import CommunityChatAccountAuthentication
from .theme_registry import valid_theme_id
from .theme_rewards import accept_theme, record_adoption
from .throttles import CommunityChatScopedThrottle


class ThemeAcceptanceView(MlaiAdminView):
    """Accept only a release whose creator and rates are already on the server."""

    authentication_classes = (CommunityChatAccountAuthentication,)
    parser_classes = (JSONParser,)

    def post(self, request, theme_id):
        if request.data != {} or not valid_theme_id(theme_id):
            return Response({"error": "invalid_theme_review"}, status=400)
        try:
            awarded = accept_theme(request.auth, theme_id)
        except IdempotencyConflictError:
            return Response({"error": "theme_reward_conflict"}, status=409)
        return Response({"accepted": True, "awarded": awarded})


class ThemeAdoptionView(APIView):
    """Accept one theme slug, deriving the selector exclusively from the session."""

    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)
    parser_classes = (JSONParser,)
    throttle_classes = (CommunityChatScopedThrottle,)
    community_chat_throttle_scope = "community_chat_theme_adoptions"

    def post(self, request):
        data = request.data
        if not isinstance(data, dict) or set(data) != {"theme_id"} or not valid_theme_id(data["theme_id"]):
            return Response({"error": "invalid_theme_selection"}, status=400)
        try:
            recorded = record_adoption(request.auth, data["theme_id"])
        except IdempotencyConflictError:
            return Response({"error": "theme_reward_conflict"}, status=409)
        return Response({"recorded": recorded}, headers={"Cache-Control": "no-store"})
