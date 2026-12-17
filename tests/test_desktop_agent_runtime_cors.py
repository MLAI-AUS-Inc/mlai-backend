"""Desktop Apps & agents preflights, without DB or endpoint I/O."""

from unittest.mock import Mock

from corsheaders.middleware import CorsMiddleware
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from core.middleware import DesktopAuthCorsMiddleware


@override_settings(
    CORS_ALLOWED_ORIGINS=["https://chat.mlai.au"],
    CORS_ALLOWED_ORIGIN_REGEXES=[],
    CORS_ALLOW_ALL_ORIGINS=False,
)
class DesktopAgentRuntimeCorsTests(SimpleTestCase):
    def preflight(self, path, *, origin="tauri://localhost", method="GET",
                  headers="authorization, content-type"):
        endpoint = Mock(side_effect=AssertionError("Preflight must not call the endpoint"))
        middleware = DesktopAuthCorsMiddleware(CorsMiddleware(endpoint))
        request = RequestFactory().options(
            path,
            HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD=method,
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS=headers,
        )
        return middleware(request)

    def test_desktop_can_load_apps_and_installations(self):
        for origin in ("tauri://localhost", "http://tauri.localhost"):
            for path in (
                "/api/v1/agent-runtime/apps/",
                "/api/v1/agent-runtime/installations/",
                "/api/v1/agent-runtime/connected/",
            ):
                with self.subTest(origin=origin, path=path):
                    response = self.preflight(path, origin=origin)
                    self.assertEqual(response.status_code, 204)
                    self.assertEqual(response["Access-Control-Allow-Origin"], origin)
                    self.assertNotIn("Access-Control-Allow-Credentials", response)

    def test_device_bound_calls_may_send_the_public_key_header(self):
        path = "/api/v1/agent-runtime/installations/00000000-0000-0000-0000-000000000001/link/"
        for method in ("GET", "POST", "DELETE"):
            with self.subTest(method=method):
                response = self.preflight(
                    path, method=method,
                    headers="Authorization, Content-Type, X-MLAI-Public-Key",
                )
                self.assertEqual(response["Access-Control-Allow-Origin"], "tauri://localhost")
                self.assertIn(
                    "x-mlai-public-key",
                    response["Access-Control-Allow-Headers"].split(", "),
                )

    def test_public_key_header_stays_off_other_account_routes(self):
        response = self.preflight(
            "/api/v1/community-chat/home/",
            headers="authorization, x-mlai-public-key",
        )
        self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_only_the_exact_startup_recovery_route_accepts_a_desktop_device_binding(self):
        base = "/api/v1/my-startup/vibe-marketing/website-connection/"
        headers = "Authorization, Content-Type, X-MLAI-Public-Key"
        for origin in ("tauri://localhost", "http://tauri.localhost"):
            for suffix in ("recovery", "recovery/?company_id=123"):
                for method in ("GET", "POST"):
                    response = self.preflight(base + suffix, origin=origin, method=method, headers=headers)
                    self.assertEqual(response["Access-Control-Allow-Origin"], origin)
                    self.assertIn("x-mlai-public-key", response["Access-Control-Allow-Headers"].split(", "))
                    self.assertNotIn("Access-Control-Allow-Credentials", response)
            for suffix in ("", "recovery/other/", "recoverys/", "prepare/"):
                response = self.preflight(base + suffix, origin=origin, headers=headers)
                self.assertNotIn("Access-Control-Allow-Origin", response)
        response = self.preflight(base + "recovery/", origin="https://other.example.invalid", headers=headers)
        self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_service_only_agent_routes_are_not_opened_to_desktop(self):
        for path in (
            "/api/v1/agent-runtime/internal/tasks/claim/",
            "/api/v1/agent-runtime/internal/dot-link/00000000-0000-0000-0000-000000000001/complete/",
            "/api/v1/agent-runtime/model/v1/chat/completions",
            "/api/v1/agent-runtime/oauth/token/",
            "/api/v1/agent-runtime/mcp/",
        ):
            with self.subTest(path=path):
                response = self.preflight(path)
                self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_actual_desktop_get_gets_the_origin_without_credentials(self):
        middleware = DesktopAuthCorsMiddleware(
            CorsMiddleware(lambda request: HttpResponse("{}", status=200))
        )
        request = RequestFactory().get(
            "/api/v1/agent-runtime/apps/", HTTP_ORIGIN="tauri://localhost"
        )
        response = middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], "tauri://localhost")
        self.assertNotIn("Access-Control-Allow-Credentials", response)
        self.assertIn("origin", response["Vary"].lower())

    def test_lookalike_origin_is_not_admitted(self):
        response = self.preflight(
            "/api/v1/agent-runtime/apps/", origin="tauri://localhost.evil.test"
        )
        self.assertNotIn("Access-Control-Allow-Origin", response)
