"""Private review controls and a task-only subset of the runtime broker."""
import hashlib
import re

from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache
from django.contrib.auth import get_user_model
from django.db import transaction
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from . import hermes_policy as policy, oauth, runtime, serializers as schema, sources, views
from .authentication import AgentAuthentication, authenticate_bearer, require_service_key
from .mcp import MCPView
from .models import AgentGrant, AgentResponsibility, AgentTask
from .policy import authorize


def grants(owner):
    return AgentGrant.objects.select_related("installation").filter(installation__owner=owner, **policy.INSTALLATION)


def ready_for_review():
    """Decline new work if basic broker prerequisites are missing."""
    from .model_proxy import ModelProxyError, model_rates
    try:
        model_rates()
        base = urlsplit(settings.AGENT_RUNTIME_MODEL_BASE_URL)
        if (base.scheme != "https" or not base.hostname or base.username or base.password or base.fragment
                or base.query or not settings.AGENT_RUNTIME_MODEL_API_KEY or not settings.AGENT_RUNTIME_MODEL_NAME
                or not settings.AGENT_RUNTIME_SLACK_READ_ENABLED):
            raise ValueError
    except (ModelProxyError, ValueError):
        raise PermissionDenied("The review model or channel source is unavailable.") from None


class Consent(schema.StrictSerializer):
    resource = serializers.RegexField(sources.RESOURCE_RE)
    allow_schedules = serializers.BooleanField(default=False)


class Connected(views.OwnerView):
    def get(self, request):
        active = grants(request.user).filter(revoked_at__isnull=True, installation__is_active=True,
                                            expires_at__gt=timezone.now()).order_by("-created_at")
        return render(request, "agent_runtime/hermes.html", {
            "agents": list(active), "schedules": settings.AGENT_RUNTIME_HERMES_SCHEDULES_ENABLED,
        })

    def post(self, request):
        data = schema.validated(Consent, request.data)
        if data["allow_schedules"] and not settings.AGENT_RUNTIME_HERMES_SCHEDULES_ENABLED:
            raise PermissionDenied("Private schedules are not enabled.")
        resources = [data["resource"]]
        scopes = policy.RECURRING if data["allow_schedules"] else policy.REVIEW
        with transaction.atomic():
            owner = get_user_model().objects.select_for_update().get(pk=request.user.pk)
            if grants(owner).filter(resources=resources, revoked_at__isnull=True,
                                    expires_at__gt=timezone.now(), installation__is_active=True).exists():
                raise ValidationError("A channel review grant already exists.")
            grant = oauth.create_grant(owner, name="Roo private review", runtime="hermes",
                                       scopes=sorted(scopes), resources=resources, expires_in_days=7, hermes_review=True)
            grant.installation.app_id = policy.APP_ID
            grant.installation.save(update_fields=("app_id", "updated_at"))
            runtime.audit("hermes.account_bound", grant=grant, binding=policy.account_binding(grant, resources[0]))
        return Response(views.grant_payload(grant), status=201)


class Channels(views.EligibleChannelsView):
    hermes_only = True

    def get(self, request):
        if request.query_params.get("community"):
            raise NotFound()
        channel_ids = list(dict.fromkeys(settings.AGENT_RUNTIME_SLACK_CHANNEL_IDS))
        if len(channel_ids) <= 1:
            return super().get(request)
        channels = []
        unavailable = 0
        # Preserve the owner picker limit across all workspaces.
        remaining = 100
        for workspace in dict.fromkeys(settings.AGENT_RUNTIME_SLACK_WORKSPACES):
            selected = channel_ids[:remaining]
            try:
                choices, missing = sources.hermes_channel_choices(request.user, workspace, selected)
                channels.extend(choices)
                unavailable += missing
            except PermissionDenied:
                pass
            except (APIException, OSError):
                unavailable += len(selected)
            remaining -= len(selected)
            if not remaining:
                break
        return Response({"channels": channels, "unavailable_count": unavailable})


class Tasks(views.OwnerView):
    def get(self, request, grant_id):
        grant = get_object_or_404(grants(request.user), pk=grant_id)
        resource = grant.resources[0] if grant.resources else ""
        policy.require_review(grant, resource)
        authorize(grant, "tasks:read")
        query = dict(grant=grant, generation=grant.generation, resource=resource, delivery={})
        items = AgentTask.objects.filter(**query).order_by("-created_at")[:50]
        tasks = [{"id": str(t.pk), "status": t.status, "instruction": t.instruction,
                  "created_at": t.created_at, "error": t.error_code,
                  "text": t.result.get("text", "") if t.status == "completed" else ""} for t in items]
        schedules = []
        if "responsibilities:read" in grant.scopes:
            authorize(grant, "responsibilities:read")
            schedules = list(AgentResponsibility.objects.filter(**query, is_active=True)
                             .order_by("next_run_at").values("id", "instruction", "next_run_at", "interval_seconds"))
        # One live source check covers the exact channel for every item, just before disclosure.
        with transaction.atomic():
            current = runtime._grant(grant_id)
            policy.require_review(current, resource)
            if current.installation.owner_id != request.user.pk:
                raise NotFound()
            authorize(current, "messages:read", resource, expected_generation=grant.generation,
                      access_checker=sources.live_access)
        return Response({"tasks": tasks, "schedules": schedules})


class Cancel(views.CancelTaskView):
    def post(self, request, task_id):
        get_object_or_404(AgentTask, pk=task_id, grant__in=grants(request.user))
        return super().post(request, task_id)


class Revoke(views.RevokeGrantView):
    def post(self, request, grant_id):
        get_object_or_404(grants(request.user), pk=grant_id)
        return super().post(request, grant_id)


class Schedule(views.ResponsibilitiesView):
    http_method_names = ["post", "options"]

    def post(self, request, grant_id):
        grant = get_object_or_404(grants(request.user), pk=grant_id)
        ready_for_review()
        data = schema.validated(schema.ResponsibilitySerializer, request.data)
        policy.require_review(grant, data["resource"], scheduled=True)
        if data["next_run_at"] <= timezone.now():
            raise ValidationError("Choose a time in the future.")
        if data["limits"] or data["interval_seconds"] not in (None, 86400):
            raise ValidationError("Choose a single review or a review every 24 hours with default limits.")
        with transaction.atomic():
            current = runtime._grant(grant_id)
            if current.installation.owner_id != request.user.pk:
                raise NotFound()
            policy.require_review(current, data["resource"], scheduled=True)
            if AgentResponsibility.objects.filter(grant=current, is_active=True).exists():
                raise ValidationError("Stop the existing schedule before creating another one.")
            return super().post(request, grant_id)


class Stop(views.OwnerView):
    def post(self, request, responsibility_id):
        row = get_object_or_404(AgentResponsibility, pk=responsibility_id, grant__in=grants(request.user))
        with transaction.atomic():
            grant = runtime._grant(row.grant_id)
            if grant.installation.owner_id != request.user.pk:
                raise NotFound()
            AgentResponsibility.objects.filter(grant=grant, pk=row.pk).update(is_active=False)
            pending = AgentTask.objects.filter(grant=grant, responsibility_id=row.pk).exclude(
                status__in=runtime.TERMINAL_STATUSES)
            for task in runtime.locked(pending):
                runtime._cancel_locked(task, now=timezone.now(), code="responsibility_stopped")
            runtime.audit("responsibility.stopped", grant=grant, responsibility_id=str(row.pk))
        return Response({"id": str(row.pk), "is_active": False})


class Service:
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        worker, admission = settings.AGENT_RUNTIME_WORKER_KEY, settings.AGENT_RUNTIME_ADMISSION_KEY
        if (worker == admission or not all(re.fullmatch(r"[!-~]{32,512}", key) for key in (worker, admission))):
            raise PermissionDenied("Private reviews require independent service credentials.")
        if "task_id" not in kwargs:
            ready_for_review()
        if "task_id" in kwargs:
            get_object_or_404(policy.partition(AgentTask.objects.all(), hermes_only=True), pk=kwargs["task_id"])


def _worker_marker():
    digest = hashlib.sha256(settings.AGENT_RUNTIME_WORKER_KEY.encode()).hexdigest()
    return "roo-hermes:worker:" + digest


class Admit(Service, views.SlackAdmissionView):
    hermes_only = True

    def get(self, request):
        """Deployment check. Neither claims work nor accesses any member data."""
        require_service_key(request, setting="AGENT_RUNTIME_ADMISSION_KEY")
        if (request.query_params.get("team") not in settings.AGENT_RUNTIME_SLACK_WORKSPACES
                or request.query_params.get("channel") not in settings.AGENT_RUNTIME_SLACK_CHANNEL_IDS
                or settings.AGENT_RUNTIME_HERMES_SCHEDULES_ENABLED
                or cache.get(_worker_marker()) is not True):
            return Response({"ready": False}, status=503)
        return Response({"ready": True, "mode": "private-review"})


def _mark_worker():
    # A telemetry outage must never discard an already issued task lease.
    try:
        cache.set(_worker_marker(), True, timeout=60)
    except Exception:
        pass


class Claim(Service, views.ClaimTaskView):
    hermes_only = True
    tool_audience = policy.TOOL_AUDIENCE
    model_audience = policy.MODEL_AUDIENCE

    def post(self, request):
        response = super().post(request)
        _mark_worker()
        return response


class Heartbeat(Service, views.HeartbeatTaskView):
    def post(self, request, task_id):
        response = super().post(request, task_id)
        _mark_worker()
        return response


class Complete(Service, views.CompleteTaskView):
    def post(self, request, task_id):
        if not isinstance(request.data, dict) or request.data.get("artifacts", []) != []:
            raise ValidationError("Private reviews are text only.")
        result = request.data.get("result")
        if (not isinstance(result, dict) or set(result) != {"text"}
                or not isinstance(result.get("text"), str) or not result["text"].strip()):
            raise ValidationError("Expected a private text result.")
        response = super().post(request, task_id)
        return Response({"task_id": str(task_id), "status": response.data["status"]})


class Fail(Service, views.FailTaskView):
    def post(self, request, task_id):
        response = super().post(request, task_id)
        return Response({"task_id": str(task_id), "status": response.data["status"]})


class ToolAuthentication(AgentAuthentication):
    def authenticate(self, request):
        principal = authenticate_bearer(request, audience=policy.TOOL_AUDIENCE, allowed_kinds=("task_tool",))
        policy.require_task(principal.task, principal.grant)
        return principal.owner, principal


class Tools(MCPView):
    authentication_classes = (ToolAuthentication,)

    def post(self, request):
        data = request.data
        if not isinstance(data, dict) or data.get("method") not in (
                "initialize", "notifications/initialized", "ping", "tools/list", "tools/call"):
            raise PermissionDenied("Unsupported method.")
        if data["method"] == "tools/call":
            params = data.get("params")
            if not isinstance(params, dict) or params.get("name") not in policy.READ_TOOLS:
                raise PermissionDenied("Private reviews have only channel and thread reads.")
        response = super().post(request)
        result = (response.data or {}).get("result")
        if isinstance(result, dict) and "tools" in result:
            result["tools"] = [tool for tool in result["tools"] if tool["name"] in policy.READ_TOOLS]
        return response
