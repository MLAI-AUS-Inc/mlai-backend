import json
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

from django.db import OperationalError
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from datetime import timedelta

from core.middleware import PointsEndpointTimeoutMiddleware, RequestLoggingMiddleware
from roo.models import ScheduledDiscoveryHeartbeat


class HealthCheckTests(TestCase):
    @patch("mlai.views.MigrationExecutor")
    def test_health_check_returns_ok_when_no_pending_migrations(self, mock_executor_cls):
        mock_executor = MagicMock()
        mock_executor.loader.graph.leaf_nodes.return_value = [("core", "0041")]
        mock_executor.migration_plan.return_value = []
        mock_executor_cls.return_value = mock_executor

        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    @patch("mlai.views.MigrationExecutor")
    def test_health_check_returns_not_ready_when_migrations_pending(self, mock_executor_cls):
        mock_executor = MagicMock()
        mock_executor.loader.graph.leaf_nodes.return_value = [("core", "0041")]
        mock_executor.migration_plan.return_value = [("core", "0041")]
        mock_executor_cls.return_value = mock_executor

        response = self.client.get("/")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "not_ready")
        self.assertEqual(response.json()["pending_migration_labels"], ["core.0041"])

    @patch("mlai.views.connections")
    def test_health_live_does_not_touch_database(self, mock_connections):
        mock_connections.__getitem__.side_effect = AssertionError("health_live should not hit the DB")

        response = self.client.get("/healthz/live")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    @patch("mlai.views.MigrationExecutor")
    @patch("mlai.views.connections")
    def test_health_ready_returns_ok_when_database_ping_succeeds(self, mock_connections, mock_executor_cls):
        mock_connection = MagicMock()
        mock_cursor = MagicMock()
        mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        mock_connections.__getitem__.return_value = mock_connection
        mock_executor = MagicMock()
        mock_executor.loader.graph.leaf_nodes.return_value = [("core", "0041")]
        mock_executor.migration_plan.return_value = []
        mock_executor_cls.return_value = mock_executor

        response = self.client.get("/healthz/ready")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        mock_cursor.execute.assert_called_once_with("SELECT 1")

    @patch("mlai.views.MigrationExecutor")
    @patch("mlai.views.connections")
    def test_health_ready_returns_503_when_migrations_pending(self, mock_connections, mock_executor_cls):
        mock_connection = MagicMock()
        mock_cursor = MagicMock()
        mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        mock_connections.__getitem__.return_value = mock_connection
        mock_executor = MagicMock()
        mock_executor.loader.graph.leaf_nodes.return_value = [("founder_tools", "0002")]
        mock_executor.migration_plan.return_value = [("founder_tools", "0002")]
        mock_executor_cls.return_value = mock_executor

        response = self.client.get("/healthz/ready")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "not_ready")
        self.assertEqual(response.json()["pending_migrations"], 1)
        self.assertEqual(response.json()["pending_migration_labels"], ["founder_tools.0002"])
        mock_cursor.execute.assert_called_once_with("SELECT 1")

    @patch("mlai.views.connections")
    def test_health_ready_returns_503_when_database_ping_fails(self, mock_connections):
        mock_connection = MagicMock()
        mock_connection.cursor.side_effect = RuntimeError("db unavailable")
        mock_connections.__getitem__.return_value = mock_connection

        response = self.client.get("/healthz/ready")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "error")

    @override_settings(
        IS_PRODUCTION_ENV=True,
        SCHEDULED_DISCOVERY_HEALTH_MAX_AGE_SECONDS=300,
    )
    @patch("mlai.views.MigrationExecutor")
    def test_health_ready_requires_recent_shared_scheduler_heartbeat(
        self,
        mock_executor_cls,
    ):
        mock_executor = MagicMock()
        mock_executor.loader.graph.leaf_nodes.return_value = [("roo", "0038")]
        mock_executor.migration_plan.return_value = []
        mock_executor_cls.return_value = mock_executor

        response = self.client.get("/healthz/ready")
        self.assertEqual(response.status_code, 503)

        heartbeat = ScheduledDiscoveryHeartbeat.objects.create(
            name="scheduled_discovery",
            last_succeeded_at=timezone.now() - timedelta(seconds=301),
        )
        response = self.client.get("/healthz/ready")
        self.assertEqual(response.status_code, 503)

        heartbeat.last_succeeded_at = timezone.now()
        heartbeat.save(update_fields=["last_succeeded_at", "updated_at"])
        response = self.client.get("/healthz/ready")
        self.assertEqual(response.status_code, 200)

        heartbeat.last_failed_at = timezone.now()
        heartbeat.last_error = "scheduler failed"
        heartbeat.save(
            update_fields=["last_failed_at", "last_error", "updated_at"]
        )
        response = self.client.get("/healthz/ready")
        self.assertEqual(response.status_code, 503)

    def test_health_points_returns_ok(self):
        response = self.client.get("/healthz/points")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertEqual(response.json()["subsystem"], "points")

    @patch("mlai.views.connections")
    def test_health_points_returns_503_when_database_ping_fails(self, mock_connections):
        mock_connection = MagicMock()
        mock_connection.cursor.side_effect = RuntimeError("db unavailable")
        mock_connections.__getitem__.return_value = mock_connection

        response = self.client.get("/healthz/points")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "error")
        self.assertEqual(response.json()["subsystem"], "points")


class RequestLoggingMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_team_reference_and_query_are_absent_from_request_and_django_error_logs(self):
        from django.utils.log import log_response

        middleware = RequestLoggingMiddleware(lambda request: HttpResponse(status=403))
        for path in ("invitations/example-ref/accept/", "requests/example-ref/decision/", "requests/status/"):
            request = self.factory.post("/api/v1/my-startup/team/" + path + "?joinReference=example-query")
            with self.assertLogs("core.middleware") as access, self.assertLogs("django.request") as errors:
                response = middleware(request)
                log_response("Forbidden: %s", request.path, response=response, request=request)
            for line in access.output + errors.output:
                self.assertIn("/api/v1/my-startup/team/", line)
                self.assertNotIn("example-ref", line)
                self.assertNotIn("example-query", line)

    @patch("core.middleware.logger")
    def test_request_logging_logs_start_and_finish_with_same_request_id(self, mock_logger):
        middleware = RequestLoggingMiddleware(lambda request: HttpResponse("ok"))
        request = self.factory.get("/healthz/ready", HTTP_X_REQUEST_ID="mlai-test-request")

        response = middleware(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Request-ID"], "mlai-test-request")
        self.assertEqual(mock_logger.info.call_count, 2)
        start_log = mock_logger.info.call_args_list[0]
        finish_log = mock_logger.info.call_args_list[1]
        self.assertEqual(start_log.args[0], "request_started request_id=%s worker_pid=%s method=%s path=%s")
        self.assertEqual(start_log.args[1], "mlai-test-request")
        self.assertIsInstance(start_log.args[2], int)
        self.assertEqual(
            finish_log.args[0],
            "request_complete request_id=%s worker_pid=%s method=%s path=%s status=%s duration_ms=%.2f",
        )
        self.assertEqual(finish_log.args[1], "mlai-test-request")
        self.assertIsInstance(finish_log.args[2], int)

    @patch("core.middleware.logger")
    def test_request_logging_redacts_health_hack_participant_query(self, mock_logger):
        middleware = RequestLoggingMiddleware(lambda request: HttpResponse("ok"))
        request = self.factory.get(
            "/api/v1/hackathons/hospital/sim-guess/status/",
            {"client_id": "aaaaaaaa-1111-4111-8111-111111111111"},
        )

        middleware(request)

        for log_call in mock_logger.info.call_args_list:
            rendered_arguments = " ".join(str(value) for value in log_call.args[1:])
            self.assertNotIn("aaaaaaaa-1111-4111-8111-111111111111", rendered_arguments)
            self.assertIn("?<redacted>", rendered_arguments)


class ServerTimingTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_reports_total_database_and_named_steps(self):
        from core.middleware import add_server_timing

        def view(request):
            add_server_timing(request, "serialize", 12.5)
            response = HttpResponse("ok")
            response["Server-Timing"] = "vibe_bootstrap;dur=20.0"
            return response

        response = RequestLoggingMiddleware(view)(self.factory.get("/x"))

        timing = response["Server-Timing"]
        self.assertTrue(timing.startswith("vibe_bootstrap;dur=20.0, app;dur="))
        self.assertIn('db;dur=0.0;desc="0 queries"', timing)
        self.assertIn("serialize;dur=12.5", timing)
        self.assertFalse(response.has_header("Timing-Allow-Origin"))

    @override_settings(CORS_ALLOWED_ORIGINS=["https://chat.mlai.au"])
    def test_timings_are_visible_only_to_allowed_origins(self):
        middleware = RequestLoggingMiddleware(lambda request: HttpResponse("ok"))
        for origin, allowed in (("https://chat.mlai.au", True), ("tauri://localhost", True),
                                ("https://evil.example", False)):
            response = middleware(self.factory.get("/x", HTTP_ORIGIN=origin))
            self.assertEqual(response.get("Timing-Allow-Origin"), origin if allowed else None)

    @patch("core.middleware.logger")
    def test_slow_requests_log_where_the_time_went(self, mock_logger):
        from core.middleware import add_server_timing

        def view(request):
            add_server_timing(request, "verify", 900)
            return HttpResponse("ok")

        middleware = RequestLoggingMiddleware(view)
        with patch("core.middleware.time.monotonic", side_effect=[0.0, 2.0]):
            middleware(self.factory.get("/slow"))
        slow = mock_logger.info.call_args_list[-1]
        self.assertTrue(slow.args[0].startswith("request_slow "))
        self.assertEqual(slow.args[7], "verify:900")

    def test_drf_views_report_steps_through_their_request_wrapper(self):
        from rest_framework.request import Request
        from core.middleware import add_server_timing

        def view(request):
            add_server_timing(Request(request), "runs", 7)
            return HttpResponse("ok")

        response = RequestLoggingMiddleware(view)(self.factory.get("/x"))
        self.assertIn("runs;dur=7.0", response["Server-Timing"])
        self.assertIn("dbmax;dur=", response["Server-Timing"])

    def test_step_clock_reports_laps_and_descriptions(self):
        from core.middleware import add_server_timing, step_clock

        def view(request):
            with patch("core.middleware.time.perf_counter", side_effect=[1.0, 1.5, 1.75]):
                lap = step_clock(request, "c")
                lap("topics")
                lap("runs")
            add_server_timing(request, "cache_ttl", 20, "ab12cd34")
            add_server_timing(None, "ignored", 1)
            return HttpResponse("ok")

        timing = RequestLoggingMiddleware(view)(self.factory.get("/x"))["Server-Timing"]
        self.assertIn("c_topics;dur=500.0", timing)
        self.assertIn("c_runs;dur=250.0", timing)
        self.assertIn('cache_ttl;dur=20.0;desc="ab12cd34"', timing)

    def test_query_timer_keeps_the_slowest_statement_without_parameters(self):
        from core.middleware import _QueryTimer

        timer = _QueryTimer()
        with patch("core.middleware.time.monotonic", side_effect=[0.0, 0.5, 1.0, 1.1]):
            timer(lambda *args: None, "SELECT  *\n FROM points WHERE user_id = %s", ("secret",), False, {})
            timer(lambda *args: None, "SELECT 1", (), False, {})
        self.assertEqual(timer.count, 2)
        self.assertEqual(timer.slowest_sql, "SELECT * FROM points WHERE user_id = %s")
        self.assertNotIn("secret", timer.slowest_sql)


class PointsEndpointTimeoutMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @patch("core.middleware.transaction.atomic", return_value=nullcontext())
    @patch("core.middleware.connection")
    def test_points_timeout_returns_503_with_request_id(self, mock_connection, _mock_atomic):
        mock_connection.vendor = "postgresql"
        mock_connection.cursor.return_value.__enter__.return_value = MagicMock()
        middleware = PointsEndpointTimeoutMiddleware(
            lambda request: (_ for _ in ()).throw(
                OperationalError("canceling statement due to statement timeout")
            )
        )
        request = self.factory.get("/api/v1/points/coworking/availability/")
        request.request_id = "mlai-timeout-request"

        response = middleware(request)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["X-Request-ID"], "mlai-timeout-request")
        payload = json.loads(response.content)
        self.assertEqual(payload["message"], "Points subsystem timed out")
        self.assertEqual(payload["error_code"], "points_timeout")
        self.assertTrue(payload["retryable"])

    @patch("core.middleware.transaction.atomic", return_value=nullcontext())
    @patch("core.middleware.connection")
    def test_points_connection_interruption_returns_503_and_closes_connection(
        self,
        mock_connection,
        _mock_atomic,
    ):
        mock_connection.vendor = "postgresql"
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = OperationalError(
            "terminating connection due to administrator command"
        )
        mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        middleware = PointsEndpointTimeoutMiddleware(lambda request: HttpResponse("ok"))
        request = self.factory.get("/api/v1/points/coworking/report/")
        request.request_id = "mlai-admin-shutdown"

        response = middleware(request)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["X-Request-ID"], "mlai-admin-shutdown")
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["message"], "Points subsystem is temporarily unavailable")
        self.assertEqual(payload["error_code"], "database_connection_interrupted")
        self.assertTrue(payload["retryable"])
        self.assertIn("terminating connection", payload["error"])
        mock_connection.close.assert_called_once()

    @patch("core.middleware.transaction.atomic", return_value=nullcontext())
    @patch("core.middleware.connection")
    def test_points_non_transient_operational_error_still_raises(self, mock_connection, _mock_atomic):
        mock_connection.vendor = "postgresql"
        mock_connection.cursor.return_value.__enter__.return_value = MagicMock()
        middleware = PointsEndpointTimeoutMiddleware(
            lambda request: (_ for _ in ()).throw(
                OperationalError("permission denied for relation coworking")
            )
        )
        request = self.factory.get("/api/v1/points/coworking/report/")
        request.request_id = "mlai-non-transient"

        with self.assertRaises(OperationalError):
            middleware(request)
