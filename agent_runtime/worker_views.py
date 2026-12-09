"""Ingress for isolated task workers, behind its own switch.

These are the only runtime routes a worker host calls: claim a task, keep its
lease, finish it, and (from inside the task container, through the worker's
broker) call task tools and the model. They are served only when both
``AGENT_RUNTIME_ENABLED`` and ``AGENT_RUNTIME_WORKER_ENABLED`` are on, so
mounting them changes nothing where the registered-Dot runtime is already live.
"""
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import NotFound

from . import views
from .authentication import authenticate_bearer, require_enabled
from .mcp import MCPView
from .model_proxy import model_chat_completions


def worker_enabled():
    return bool(getattr(settings, "AGENT_RUNTIME_ENABLED", False)
                and getattr(settings, "AGENT_RUNTIME_WORKER_ENABLED", False))


def require_worker_enabled():
    require_enabled()
    if not getattr(settings, "AGENT_RUNTIME_WORKER_ENABLED", False):
        raise NotFound("Agent runtime is not available.")


class WorkerIngress:
    """Close the route before authentication, throttling or any query."""

    # One worker host makes every call, so the per-address member limit
    # (``agent_runtime``, 60/minute) would cap the whole pool.
    throttle_scope = "agent_runtime_worker"

    def initial(self, request, *args, **kwargs):
        require_worker_enabled()
        super().initial(request, *args, **kwargs)


class TaskToolAuthentication(BaseAuthentication):
    """Only a credential minted for one running task; never a member's token."""

    def authenticate(self, request):
        principal = authenticate_bearer(request, allowed_kinds=("task_tool",))
        return principal.owner, principal

    def authenticate_header(self, request):
        return "Bearer"


class WorkerClaimTaskView(WorkerIngress, views.ClaimTaskView):
    pass


class WorkerHeartbeatTaskView(WorkerIngress, views.HeartbeatTaskView):
    pass


class WorkerCompleteTaskView(WorkerIngress, views.CompleteTaskView):
    pass


class WorkerFailTaskView(WorkerIngress, views.FailTaskView):
    pass


class WorkerTaskMCPView(WorkerIngress, MCPView):
    authentication_classes = (TaskToolAuthentication,)

    def handle_exception(self, exc):
        # No OAuth discovery hint: a task credential cannot be obtained there.
        return views.AgentView.handle_exception(self, exc)


@csrf_exempt
def worker_model_chat_completions(request):
    if not worker_enabled():
        return JsonResponse({"error": "not_found"}, status=404)
    return model_chat_completions(request)
