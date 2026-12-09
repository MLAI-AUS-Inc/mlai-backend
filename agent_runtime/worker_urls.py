"""Worker ingress only; member setup stays in native_setup_urls.

Paths are fixed by the worker contract: the controller posts under
``internal/tasks/`` with the worker key, and the task container reaches
``mcp/`` and ``model/v1/chat/completions`` with its task credentials.
"""
from django.urls import path

from . import worker_views

urlpatterns = [
    path("internal/tasks/claim/", worker_views.WorkerClaimTaskView.as_view()),
    path("internal/tasks/<uuid:task_id>/heartbeat/", worker_views.WorkerHeartbeatTaskView.as_view()),
    path("internal/tasks/<uuid:task_id>/complete/", worker_views.WorkerCompleteTaskView.as_view()),
    path("internal/tasks/<uuid:task_id>/fail/", worker_views.WorkerFailTaskView.as_view()),
    path("mcp/", worker_views.WorkerTaskMCPView.as_view()),
    path("model/v1/chat/completions", worker_views.worker_model_chat_completions),
]
