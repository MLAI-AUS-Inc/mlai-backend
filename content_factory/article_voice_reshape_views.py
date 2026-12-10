"""HTTP surface for agent-reshaped articles (see article_voice_reshape.py).

Content Factory uses the service views with its own key
(CONTENT_FACTORY_VOICE_RESHAPE_KEY), not the shared service key, because these
requests end with text sent in a founder's name. Founders use
``ArticleVoiceAgentView`` to choose "Use <agent>" or "Use Roo".
"""

from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from . import article_voice_reshape as reshape

NO_STORE = {"Cache-Control": "private, no-store"}


class HasVoiceReshapeKey(permissions.BasePermission):
    def has_permission(self, request, view):
        return reshape.service_key_matches(request.META.get("HTTP_X_VOICE_RESHAPE_KEY"))


def _refused(exc):
    return Response({"state": "declined", "reason": exc.reason, "final": True}, status=exc.status, headers=NO_STORE)


class VoiceReshapeRequestView(APIView):
    authentication_classes = []
    permission_classes = [HasVoiceReshapeKey]

    def post(self, request, run_id):
        try:
            row = reshape.create_request(run_id, request.data)
        except reshape.Refused as exc:
            return _refused(exc)
        return Response(reshape.status_payload(row), status=201, headers=NO_STORE)


class VoiceReshapeStatusView(APIView):
    authentication_classes = []
    permission_classes = [HasVoiceReshapeKey]
    outcome = False

    def _row(self, run_id, request_id):
        from .models import ArticleVoiceReshape
        return ArticleVoiceReshape.objects.filter(run_id=run_id, request_id=request_id).first()

    def get(self, request, run_id, request_id):
        row = self._row(run_id, request_id)
        if row is None:
            return Response({"reason": "unknown_request"}, status=404, headers=NO_STORE)
        row = reshape.finish_if_overdue(row)
        reshape.touch_run(row)
        return Response(reshape.status_payload(row), headers=NO_STORE)

    def post(self, request, run_id, request_id):
        if not self.outcome:
            return Response(status=405)
        row = self._row(run_id, request_id)
        if row is None:
            return Response({"reason": "unknown_request"}, status=404, headers=NO_STORE)
        try:
            reshape.record_outcome(row, request.data)
        except reshape.Refused as exc:
            return Response({"reason": exc.reason}, status=exc.status, headers=NO_STORE)
        return Response({"recorded": True}, headers=NO_STORE)


class ArticleVoiceAgentView(APIView):
    """GET the founder's agents, choice and recent reshapes; PUT a new choice."""

    def get(self, request):
        from .vibe_marketing_views import _resolve_context_or_response
        context, error = _resolve_context_or_response(request, require_domain=False)
        if error:
            return error
        return Response(reshape.founder_payload(user=request.user, organization=context.organization), headers=NO_STORE)

    def put(self, request):
        from .vibe_marketing_views import _resolve_context_or_response
        context, error = _resolve_context_or_response(request, require_domain=False)
        if error:
            return error
        if not reshape.available_for(context.organization):
            return Response({"detail": "Agent drafting is not available for this startup yet."}, status=404)
        agent_id = request.data.get("agentId")
        if agent_id is not None and not isinstance(agent_id, str):
            return Response({"detail": "Choose an agent or Roo."}, status=400)
        try:
            reshape.save_choice(user=request.user, organization=context.organization,
                                installation_id=agent_id, consent=request.data.get("consent"))
        except reshape.Refused as exc:
            detail = {"consent_required": "Agree to let MLAI send the paragraphs to your agent first.",
                      "agent_unavailable": "That agent is not connected to your account."}.get(exc.reason, exc.reason)
            return Response({"detail": detail, "code": exc.reason}, status=exc.status)
        return Response(reshape.founder_payload(user=request.user, organization=context.organization), headers=NO_STORE)
