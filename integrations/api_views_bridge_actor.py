"""Read-only identity handoff from the Chat bridge to Public Roo."""

from django.http import HttpResponse
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import HasStrictRooApiKey
from integrations.services.community_bridge.roo_actor import BridgeActorError, resolve_roo_actor
from integrations.services.community_bridge.private_roo_actor import resolve_roo_dm_actor


class CommunityBridgeRooActorView(APIView):
    """Require Roo's credential before exposing the verified message author."""

    authentication_classes = []
    permission_classes = [HasStrictRooApiKey]

    def get(self, request):
        """Resolve a scoped delivery or read one of its verified meme images."""
        try:
            image = request.query_params.get("image_sha256")
            actor = resolve_roo_actor(purpose=request.query_params.get("purpose", "mention"), image_sha256=image, **{
                name: request.query_params.get(name, "")
                for name in ("workspace_id", "channel_id", "message_id", "thread_ts", "bridge_user_id")
            })
        except BridgeActorError as exc:
            return Response({"error": exc.code}, status=exc.status)
        if image is not None:
            data, mime = actor
            return HttpResponse(data, content_type=mime, headers={"Cache-Control": "no-store"})
        return Response(actor, headers={"Cache-Control": "no-store"})


class PrivateBridgeRooActorView(APIView):
    """Read only the owner authority and body digest of a private Roo delivery."""

    authentication_classes = []
    permission_classes = [HasStrictRooApiKey]

    def get(self, request):
        try:
            actor = resolve_roo_dm_actor(**{
                name: request.query_params.get(name, "")
                for name in ("workspace_id", "channel_id", "message_id", "thread_ts", "bridge_user_id")
            })
        except BridgeActorError as exc:
            return Response({"error": exc.code}, status=exc.status, headers={"Cache-Control": "no-store"})
        return Response(actor, headers={"Cache-Control": "no-store"})
