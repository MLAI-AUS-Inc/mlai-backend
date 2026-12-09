"""Database/network-free tests for the isolated task-worker ingress.

The worker routes are mounted in production but must stay closed until
AGENT_RUNTIME_WORKER_ENABLED is switched on in addition to the runtime itself.
"""
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import patch
import uuid

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from agent_runtime import worker_urls, worker_views
from agent_runtime.mcp import MCPView

API = "/api/v1/agent-runtime/"
WORKER_KEY = "w" * 40
TASK = uuid.UUID("00000000-0000-0000-0000-000000000001")
ROUTES = {
    "internal/tasks/claim/": worker_views.WorkerClaimTaskView,
    f"internal/tasks/{TASK}/heartbeat/": worker_views.WorkerHeartbeatTaskView,
    f"internal/tasks/{TASK}/complete/": worker_views.WorkerCompleteTaskView,
    f"internal/tasks/{TASK}/fail/": worker_views.WorkerFailTaskView,
    "mcp/": worker_views.WorkerTaskMCPView,
}
MODEL = "model/v1/chat/completions"
ON = dict(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_WORKER_ENABLED=True,
          AGENT_RUNTIME_WORKER_KEY=WORKER_KEY, AGENT_RUNTIME_RESOURCE="https://api.example/mcp/")


def call(path, payload=None, *, token=None):
    """Dispatch through the production URL table, without the throttle cache."""
    headers = {"HTTP_AUTHORIZATION": "Bearer " + token} if token else {}
    request = APIRequestFactory().post(API + path, payload or {}, format="json", **headers)
    match = resolve(API + path)
    view_class = getattr(match.func, "view_class", None)
    if view_class is None:
        return match.func(request, *match.args, **match.kwargs)
    with patch.object(view_class, "throttle_classes", ()):
        return match.func(request, *match.args, **match.kwargs)


def task_credential(kind="task_tool"):
    now = timezone.now()
    owner = NS(pk=7, is_active=True, is_authenticated=True)
    grant = NS(pk=uuid.uuid4(), installation=NS(owner=owner, is_active=True, name="Roo", pk=uuid.uuid4()),
               generation=2, revoked_at=None, expires_at=now + timedelta(days=1),
               scopes=["tasks:write"], resources=[])
    task = None
    if kind.startswith("task_"):
        task = NS(pk=TASK, grant_id=grant.pk, status="running", generation=2, lease_epoch=1, resource="",
                  lease_expires_at=now + timedelta(seconds=60), deadline_at=now + timedelta(seconds=300))
    return NS(grant=grant, kind=kind, audience=ON["AGENT_RUNTIME_RESOURCE"], revoked_at=None,
              expires_at=now + timedelta(minutes=5), generation=2, scopes=["tasks:write"],
              task_id=task.pk if task else None, task=task, lease_epoch=1 if task else None,
              oauth_binding=None)


def stored(credential):
    """Stand in for the one credential lookup; no database is opened."""
    manager = patch("agent_runtime.models.AgentCredential.objects")
    objects = manager.start()
    objects.select_related.return_value.filter.return_value.first.return_value = credential
    return manager


class WorkerMountTests(SimpleTestCase):
    def test_production_serves_exactly_the_worker_contract(self):
        for path, view_class in ROUTES.items():
            with self.subTest(path=path):
                self.assertIs(resolve(API + path).func.view_class, view_class)
        self.assertIs(resolve(API + MODEL).func, worker_views.worker_model_chat_completions)
        self.assertEqual(len(worker_urls.urlpatterns), len(ROUTES) + 1)

    def test_the_rest_of_the_runtime_stays_unmounted(self):
        from django.urls import Resolver404
        for path in ("internal/tasks/admit-slack/", "internal/events/", "oauth/token/", "oauth/authorize/",
                     "tasks/", f"tasks/{TASK}/cancel/", f"actions/{TASK}/", f"artifacts/{TASK}/",
                     f"grants/{TASK}/tasks/", f"grants/{TASK}/responsibilities/", "connected/", "channels/"):
            with self.subTest(path=path), self.assertRaises(Resolver404):
                resolve(API + path)

    def test_member_setup_routes_still_resolve_first(self):
        from agent_runtime.native_views import NativeAppsView
        self.assertIs(resolve(API + "apps/").func.view_class, NativeAppsView)

    def test_worker_calls_have_their_own_rate_limit(self):
        rates = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        self.assertIn("agent_runtime_worker", rates)
        for view_class in ROUTES.values():
            with self.subTest(view=view_class.__name__):
                self.assertEqual(view_class.throttle_scope, "agent_runtime_worker")
        self.assertEqual(MCPView.throttle_scope, "agent_runtime")

    def test_the_new_switch_is_off_unless_set(self):
        self.assertFalse(settings.AGENT_RUNTIME_WORKER_ENABLED)


class WorkerSwitchTests(SimpleTestCase):
    def assert_closed(self):
        with patch("agent_runtime.authentication.bearer_value") as bearer, \
                patch.object(worker_views, "authenticate_bearer") as agent, \
                patch.object(worker_views, "model_chat_completions") as model, \
                patch("agent_runtime.views.runtime") as runtime:
            for path in (*ROUTES, MODEL):
                with self.subTest(path=path):
                    self.assertEqual(call(path, token=WORKER_KEY).status_code, 404)
        # Closed before any credential is read or any runtime call is made.
        bearer.assert_not_called()
        agent.assert_not_called()
        model.assert_not_called()
        self.assertEqual(runtime.mock_calls, [])

    @override_settings(**{**ON, "AGENT_RUNTIME_WORKER_ENABLED": False})
    def test_a_live_runtime_alone_does_not_open_worker_routes(self):
        self.assert_closed()

    @override_settings(**{**ON, "AGENT_RUNTIME_ENABLED": False})
    def test_the_worker_switch_alone_does_not_open_worker_routes(self):
        self.assert_closed()

    @override_settings(AGENT_RUNTIME_ENABLED=False, AGENT_RUNTIME_WORKER_ENABLED=False)
    def test_every_worker_route_stops_before_database_access(self):
        # Same guarantee as the unmounted table in test_core: with the rollout
        # off, calling the view opens no connection (this runner has none).
        factory = APIRequestFactory()
        for route in worker_urls.urlpatterns:
            kwargs = {name: uuid.uuid4() for name in route.pattern.converters}
            request = factory.post(API + "test/", {}, format="json", HTTP_AUTHORIZATION="Bearer " + WORKER_KEY)
            with self.subTest(route=str(route.pattern)):
                self.assertEqual(route.callback(request, **kwargs).status_code, 404)


@override_settings(**ON)
class WorkerKeyTests(SimpleTestCase):
    def test_controller_routes_need_the_worker_key(self):
        with patch("agent_runtime.views.runtime") as runtime:
            for path, view_class in ROUTES.items():
                if view_class is worker_views.WorkerTaskMCPView:
                    continue
                for token in (None, "x" * 40, WORKER_KEY[:-1]):
                    with self.subTest(path=path, token=token):
                        self.assertIn(call(path, token=token).status_code, (401, 403))
        self.assertEqual(runtime.mock_calls, [])

    @override_settings(AGENT_RUNTIME_WORKER_KEY="short")
    def test_a_missing_or_short_key_fails_closed(self):
        with patch("agent_runtime.views.runtime") as runtime:
            self.assertIn(call("internal/tasks/claim/", {"worker_id": "roo-1"}, token="short").status_code, (401, 403))
        self.assertEqual(runtime.mock_calls, [])

    def test_the_worker_key_reaches_claim(self):
        with patch("agent_runtime.views.runtime.claim_task", return_value=None) as claim:
            response = call("internal/tasks/claim/", {"worker_id": "roo-1"}, token=WORKER_KEY)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"task": None})
        self.assertEqual(claim.call_args.kwargs["worker_id"], "roo-1")
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_a_task_credential_is_not_a_worker_key(self):
        manager = stored(task_credential())
        self.addCleanup(manager.stop)
        with patch("agent_runtime.views.runtime") as runtime:
            response = call("internal/tasks/claim/", {"worker_id": "roo-1"}, token="mlai_agent_" + "t" * 40)
        self.assertIn(response.status_code, (401, 403))
        self.assertEqual(runtime.mock_calls, [])


@override_settings(**ON)
class WorkerTaskToolTests(SimpleTestCase):
    PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    TOKEN = "mlai_agent_" + "t" * 40

    def rpc(self, credential, token=TOKEN):
        manager = stored(credential)
        self.addCleanup(manager.stop)
        return call("mcp/", self.PING, token=token)

    def test_a_running_task_credential_is_served(self):
        response = self.rpc(task_credential())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_a_member_access_token_is_refused_here(self):
        # The same token is valid on the member MCP endpoint; on the worker
        # mount only authority bound to one running task is accepted.
        response = self.rpc(task_credential(kind="access"))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], "Bearer")

    def test_a_model_credential_cannot_call_tools(self):
        self.assertEqual(self.rpc(task_credential(kind="task_model")).status_code, 401)

    def test_the_worker_key_cannot_call_tools(self):
        self.assertEqual(self.rpc(task_credential(), token=WORKER_KEY).status_code, 401)

    def test_a_finished_task_loses_its_tools(self):
        credential = task_credential()
        credential.task.status = "completed"
        self.assertEqual(self.rpc(credential).status_code, 401)


class WorkerModelRouteTests(SimpleTestCase):
    @override_settings(**ON)
    def test_the_model_route_hands_over_only_when_open(self):
        with patch.object(worker_views, "model_chat_completions", return_value=NS(status_code=200)) as model:
            self.assertEqual(call(MODEL, token="mlai_agent_" + "m" * 40).status_code, 200)
        model.assert_called_once()

    @override_settings(**ON)
    def test_the_model_route_refuses_a_tool_credential(self):
        manager = stored(task_credential())
        self.addCleanup(manager.stop)
        with patch("agent_runtime.model_proxy.upstream_completion") as upstream:
            response = call(MODEL, {"model": "m", "messages": []}, token="mlai_agent_" + "t" * 40)
        self.assertIn(response.status_code, (401, 403))
        upstream.assert_not_called()
