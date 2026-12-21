"""Authenticated MLAI Arcade round reads, pulls and dismissal receipts."""

from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import arcade, arcade_passes, level_up
from .authentication import CommunityChatAccountAuthentication
from .throttles import CommunityChatScopedThrottle


class ArcadeView(APIView):
    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (CommunityChatScopedThrottle,)
    community_chat_throttle_scope = "community_chat_home"

    @property
    def supports_passes(self):
        """Older clients validate a closed set of prize names."""
        return self.request.query_params.get("passes") == "1"

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class ArcadeRoundsView(ArcadeView):
    def get(self, request):
        rows = arcade.rounds_for(request.user).order_by("created_at", "id")
        if not self.supports_passes:
            rows = rows.exclude(status="revealed", metadata__prize__in=arcade_passes.PRIZES)
        trigger = request.query_params.get("trigger")
        if trigger:
            if trigger not in ("pulse", "level"):
                return Response({"detail": "Unknown round trigger."}, status=400)
            rows = rows.filter(source__trigger=trigger)
        if "updateId" in request.query_params:
            update_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1).run_validation(
                request.query_params["updateId"])
            row = rows.filter(source_key=f"arcade:pulse:{update_id}", source__trigger="pulse").first()
            if row and row.status == "acknowledged":
                return Response({"rounds": [], "completed": arcade.completed_pulse_play(row, update_id)})
            pending = [arcade.round_payload(row)] if row and row.status in ("ready", "revealed") else []
            return Response({"rounds": pending})
        rows = rows.filter(status__in=("ready", "revealed"))
        return Response({"rounds": [arcade.round_payload(row) for row in rows[:50]]})


class ArcadeSpinView(ArcadeView):
    def post(self, request, round_id):
        result = arcade.spin(request.user, round_id, passes=self.supports_passes)
        if not self.supports_passes and result["prize"] in arcade_passes.PRIZES:
            return Response({"detail": "Open this result in an updated version of MLAI Chat."}, status=409)
        return Response(result)


class ArcadeVerificationView(ArcadeView):
    community_chat_throttle_scope = "mlai_arcade_verification"

    def post(self, request, round_id):
        from .arcade_welcome import request_verification

        return Response({"status": request_verification(request.user, round_id)})


class ArcadeAcknowledgeView(ArcadeView):
    def post(self, request, round_id):
        rows = arcade.rounds_for(request.user).filter(pk=round_id)
        if not rows.filter(status="revealed").update(status="acknowledged", updated_at=timezone.now()):
            if get_object_or_404(rows).status != "acknowledged":
                return Response({"detail": "Reveal this prize before dismissing it."}, status=409)
        return Response(status=204)


class LevelUpView(ArcadeView):
    """Read the confirmed ladder position, celebration, and all pending plays."""

    def get(self, request):
        return Response(level_up.summary(request.user, passes=self.supports_passes))


class CelebrationInput(serializers.Serializer):
    round_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=200,
    )


class LevelUpAcknowledgeView(ArcadeView):
    """Mark the selected crossings seen independently of their Arcade results."""

    def post(self, request):
        data = CelebrationInput(data=request.data)
        data.is_valid(raise_exception=True)
        level_up.acknowledge(request.user, data.validated_data["round_ids"])
        return Response(status=204)


class LevelUpClaimView(ArcadeView):
    """Confirm the displayed levels without consuming the linked play."""

    def post(self, request):
        data = CelebrationInput(data=request.data)
        data.is_valid(raise_exception=True)
        result = level_up.claim(request.user, data.validated_data["round_ids"], passes=self.supports_passes)
        if result is None:
            return Response({"detail": "Your level changed. Refresh your Profile."}, status=409)
        return Response(result)
