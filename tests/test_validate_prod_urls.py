from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch
import urllib.error

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from core.management.commands.validate_prod_urls import (
    validate_prod_url_settings,
    validate_service_url_connectivity,
)


VALID_PROD_URL_SETTINGS = {
    "APP_ENV": "production",
    "DEBUG": False,
    "DEFAULT_BACKEND_URL": "https://api.mlai.au",
    "DEFAULT_FRONTEND_URL": "https://mlai.au",
    "MEDHACK_URL": "https://mlai.au",
    "ESAFETY_URL": "https://mlai.au",
    "VIBE_RAISING_URL": "https://mlai.au",
    "FOUNDER_TOOLS_URL": "https://mlai.au",
    "COMMUNITY_CHAT_API_AUDIENCE": "https://api.mlai.au",
    "COMMUNITY_CHAT_FRONTEND_URL": "https://chat.mlai.au",
    "COMMUNITY_CHAT_RELAY_URL": "wss://chat.mlai.au",
    "COMMUNITY_CHAT_ADAPTER_URL": "http://10.126.0.9:3100",
    "COMMUNITY_CHAT_ADAPTER_TOKEN": "adapter-token-independent-00000000000000",
    "COMMUNITY_CHAT_EMAIL_CODE_PEPPER": "email-code-pepper-independent-00000000",
    "COMMUNITY_CHAT_EMAIL_CODE_DELIVERY_SECRET": "email-delivery-independent-0000000000",
    "COMMUNITY_CHAT_EMAIL_CODE_AUTH_ENABLED": True,
    "COMMUNITY_CHAT_PASSWORD_AUTH_ENABLED": False,
    "COMMUNITY_CHAT_DEVICE_AUTH_ENABLED": True,
    "SYSTEM_EMAIL_RESEND_MESSAGES": ("all",),
    "SYSTEM_EMAIL_RESEND_API_KEY": "synthetic-system-key",
    "MLAI_SYSTEM_FROM_EMAIL": "MLAI <notifications@notify.mlai.au>",
    "SYSTEM_EMAIL_RESEND_WEBHOOK_SECRET": "synthetic-webhook-secret",
    "SECRET_KEY": "django-production-test-key-independent",
    "COMMUNITY_CHAT_ALLOWED_ORIGINS": [
        "https://chat.mlai.au",
        "tauri://localhost",
        "http://tauri.localhost",
        "mlaichat://callback",
    ],
    "GOOGLE_OAUTH_REDIRECT_URI": "https://api.mlai.au/integrations/callback/google",
    "GITHUB_OAUTH_REDIRECT_URI": "https://api.mlai.au/integrations/callback/github",
    "STRIPE_OAUTH_REDIRECT_URI": "https://api.mlai.au/integrations/callback/stripe",
    "XERO_OAUTH_REDIRECT_URI": "https://api.mlai.au/integrations/callback/xero",
    "NOTION_OAUTH_REDIRECT_URI": "https://api.mlai.au/integrations/callback/notion",
    "GOOGLE_DRIVE_OAUTH_REDIRECT_URI": "https://api.mlai.au/integrations/callback/google-drive",
    "SLACK_OAUTH_REDIRECT_URI": "https://api.mlai.au/integrations/callback/slack",
    "CONTENT_FACTORY_URL": "http://10.126.0.4:8000",
    "VALLEY_HARNESS_URL": "http://10.126.0.6:8080",
    "VALLEY_HARNESS_API_KEY": "valley-key",
    "ALLOWED_HOSTS": ["api.mlai.au", "10.126.0.2"],
    "CORS_ALLOWED_ORIGINS": [
        "https://chat.mlai.au",
        "https://mlai.au",
        "https://ops.mlai.au",
        "https://www.mlai.au",
    ],
    "CSRF_TRUSTED_ORIGINS": [
        "https://api.mlai.au",
        "https://chat.mlai.au",
        "https://mlai.au",
        "https://ops.mlai.au",
        "https://www.mlai.au",
    ],
}


class ValidateProdUrlsTests(SimpleTestCase):
    def _validation_errors(self, **overrides):
        settings = {**VALID_PROD_URL_SETTINGS, **overrides}
        with override_settings(**settings):
            return validate_prod_url_settings()

    def test_valid_prod_urls_allow_http_internal_service_hosts(self):
        self.assertEqual(self._validation_errors(), [])

    def test_normal_password_sign_in_can_coexist_with_required_email_and_device_auth(self):
        self.assertEqual(self._validation_errors(COMMUNITY_CHAT_PASSWORD_AUTH_ENABLED=True), [])

    def test_enabled_turnstile_requires_api_widget_host_and_keys(self):
        valid = {
            "COMMUNITY_CHAT_TURNSTILE_ENABLED": True,
            "TURNSTILE_SITE_KEY": "synthetic-site",
            "TURNSTILE_SECRET": "synthetic-secret",
            "TURNSTILE_HOSTNAMES": ["api.mlai.au"],
        }
        self.assertEqual(self._validation_errors(**valid), [])
        for invalid in (
            {"TURNSTILE_SITE_KEY": ""}, {"TURNSTILE_SECRET": ""},
            {"TURNSTILE_HOSTNAMES": ["chat.mlai.au"]},
            {"TURNSTILE_HOSTNAMES": ["api.mlai.au", "localhost"]},
        ):
            errors = self._validation_errors(**{**valid, **invalid})
            self.assertTrue(any("Chat Turnstile" in error for error in errors))

    def test_content_factory_docker_alias_is_rejected_by_default(self):
        errors = self._validation_errors(CONTENT_FACTORY_URL="http://content-factory-web:8000")

        self.assertTrue(
            any(
                "CONTENT_FACTORY_URL uses Docker-only service host 'content-factory-web'" in error
                for error in errors
            )
        )

    def test_valley_docker_alias_is_rejected_by_default(self):
        errors = self._validation_errors(VALLEY_HARNESS_URL="http://valley-api:8080")

        self.assertTrue(
            any("VALLEY_HARNESS_URL uses Docker-only service host 'valley-api'" in error for error in errors)
        )

    def test_valley_docker_alias_can_be_allowed_for_same_host_deployments(self):
        errors = self._validation_errors(
            VALLEY_HARNESS_URL="http://valley-api:8080",
            CONTENT_FACTORY_URL="http://content-factory-web:8000",
            ALLOW_DOCKER_SERVICE_ALIASES=True,
        )

        self.assertEqual(errors, [])

    def test_public_url_must_use_https_in_production(self):
        errors = self._validation_errors(DEFAULT_BACKEND_URL="http://api.mlai.au")

        self.assertIn("DEFAULT_BACKEND_URL must use https in production.", errors)

    def test_oauth_redirect_uri_must_use_https_in_production(self):
        errors = self._validation_errors(
            GOOGLE_OAUTH_REDIRECT_URI="http://api.mlai.au/integrations/callback/google"
        )

        self.assertIn("GOOGLE_OAUTH_REDIRECT_URI must use https in production.", errors)

    def test_https_raw_ip_service_url_is_rejected(self):
        errors = self._validation_errors(CONTENT_FACTORY_URL="https://209.38.83.23")

        self.assertTrue(
            any(error.startswith("CONTENT_FACTORY_URL uses https with a raw IP address.") for error in errors)
        )

    def test_required_cors_and_csrf_origins_are_enforced(self):
        errors = self._validation_errors(
            CORS_ALLOWED_ORIGINS=[
                "https://mlai.au",
                "https://ops.mlai.au",
            ],
            CSRF_TRUSTED_ORIGINS=[
                "https://mlai.au",
                "https://ops.mlai.au",
                "https://www.mlai.au",
            ],
        )

        self.assertIn(
            "CORS_ALLOWED_ORIGINS is missing required origin(s): "
            "https://chat.mlai.au, https://www.mlai.au.",
            errors,
        )
        self.assertIn(
            "CSRF_TRUSTED_ORIGINS is missing required origin(s): "
            "https://api.mlai.au, https://chat.mlai.au.",
            errors,
        )

    def test_ops_origin_is_required_and_plane_origin_is_not(self):
        errors = self._validation_errors(
            CORS_ALLOWED_ORIGINS=[
                "https://chat.mlai.au",
                "https://mlai.au",
                "https://www.mlai.au",
            ],
            CSRF_TRUSTED_ORIGINS=[
                "https://api.mlai.au",
                "https://chat.mlai.au",
                "https://mlai.au",
                "https://www.mlai.au",
            ],
        )

        self.assertIn(
            "CORS_ALLOWED_ORIGINS is missing required origin(s): https://ops.mlai.au.",
            errors,
        )
        self.assertIn(
            "CSRF_TRUSTED_ORIGINS is missing required origin(s): https://ops.mlai.au.",
            errors,
        )

        forbidden_errors = self._validation_errors(
            CORS_ALLOWED_ORIGINS=[
                *VALID_PROD_URL_SETTINGS["CORS_ALLOWED_ORIGINS"],
                "https://admin.mlai.au",
                "http://tauri.localhost",
                "tauri://localhost",
            ],
            CSRF_TRUSTED_ORIGINS=[
                *VALID_PROD_URL_SETTINGS["CSRF_TRUSTED_ORIGINS"],
                "https://admin.mlai.au",
                "http://tauri.localhost",
                "tauri://localhost",
            ],
        )
        self.assertIn(
            "CORS_ALLOWED_ORIGINS contains forbidden origin(s): "
            "http://tauri.localhost, https://admin.mlai.au, tauri://localhost.",
            forbidden_errors,
        )
        self.assertIn(
            "CSRF_TRUSTED_ORIGINS contains forbidden origin(s): "
            "http://tauri.localhost, https://admin.mlai.au, tauri://localhost.",
            forbidden_errors,
        )

    def test_private_backend_ip_must_be_allowed_host(self):
        errors = self._validation_errors(ALLOWED_HOSTS=["api.mlai.au"])

        self.assertIn("ALLOWED_HOSTS is missing required host(s): 10.126.0.2.", errors)

    def test_community_chat_production_endpoints_are_exact(self):
        errors = self._validation_errors(
            COMMUNITY_CHAT_FRONTEND_URL="https://chat-preview.mlai.au",
            COMMUNITY_CHAT_RELAY_URL="wss://chat.mlai.au/relay",
            COMMUNITY_CHAT_API_AUDIENCE="https://api.mlai.au/api/v1",
        )

        self.assertIn(
            "COMMUNITY_CHAT_FRONTEND_URL must be exactly https://chat.mlai.au in production.",
            errors,
        )
        self.assertIn(
            "COMMUNITY_CHAT_RELAY_URL must be exactly wss://chat.mlai.au in production.",
            errors,
        )
        self.assertIn(
            "COMMUNITY_CHAT_API_AUDIENCE must be exactly https://api.mlai.au in production.",
            errors,
        )

    def test_deploy_workflow_supplies_community_chat_production_contract(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml").read_text()

        self.assertIn("COMMUNITY_CHAT_API_AUDIENCE: https://api.mlai.au", workflow)
        self.assertIn("COMMUNITY_CHAT_FRONTEND_URL: https://chat.mlai.au", workflow)
        self.assertIn("COMMUNITY_CHAT_RELAY_URL: wss://chat.mlai.au", workflow)
        self.assertIn('COMMUNITY_CHAT_EMAIL_CODE_AUTH_ENABLED: "true"', workflow)
        self.assertIn('COMMUNITY_CHAT_PASSWORD_AUTH_ENABLED: "true"', workflow)
        self.assertIn("COMMUNITY_CHAT_PASSWORD_AUTH_ENABLED: ${{ vars.COMMUNITY_CHAT_PASSWORD_AUTH_ENABLED || 'false' }}", workflow)
        self.assertIn('COMMUNITY_CHAT_DEVICE_AUTH_ENABLED: "true"', workflow)
        self.assertIn("SYSTEM_EMAIL_RESEND_MESSAGES: all", workflow)
        self.assertIn(
            "COMMUNITY_CHAT_ALLOWED_ORIGINS: "
            "https://chat.mlai.au,tauri://localhost,http://tauri.localhost,mlaichat://callback",
            workflow,
        )
        self.assertIn(
            "CORS_ALLOWED_ORIGINS: "
            "https://mlai.au,https://www.mlai.au,https://ops.mlai.au,https://chat.mlai.au",
            workflow,
        )

    def test_community_chat_production_origins_exclude_loopback(self):
        errors = self._validation_errors(
            COMMUNITY_CHAT_ALLOWED_ORIGINS=[
                "https://chat.mlai.au",
                "http://localhost:3001",
            ]
        )

        self.assertIn(
            "COMMUNITY_CHAT_ALLOWED_ORIGINS contains development origin(s): "
            "http://localhost:3001.",
            errors,
        )

    def test_community_chat_production_requires_exact_native_app_origins(self):
        errors = self._validation_errors(
            COMMUNITY_CHAT_ALLOWED_ORIGINS=[
                "https://chat.mlai.au",
            ],
        )

        self.assertIn(
            "COMMUNITY_CHAT_ALLOWED_ORIGINS is missing required origin(s): "
            "http://tauri.localhost, mlaichat://callback, tauri://localhost.",
            errors,
        )

    def test_community_chat_production_requires_email_code_and_browser_handoff(self):
        errors = self._validation_errors(
            COMMUNITY_CHAT_EMAIL_CODE_AUTH_ENABLED=False,
            COMMUNITY_CHAT_PASSWORD_AUTH_ENABLED=True,
            COMMUNITY_CHAT_DEVICE_AUTH_ENABLED=False,
            SYSTEM_EMAIL_RESEND_MESSAGES=("chat_sign_in_code",),
        )

        self.assertIn(
            "COMMUNITY_CHAT_EMAIL_CODE_AUTH_ENABLED must be true in production.",
            errors,
        )
        self.assertIn(
            "COMMUNITY_CHAT_DEVICE_AUTH_ENABLED must be true in production.",
            errors,
        )
        self.assertIn(
            "SYSTEM_EMAIL_RESEND_MESSAGES must include all in production.",
            errors,
        )

    def test_community_chat_production_requires_private_adapter_and_independent_secrets(self):
        shared_secret = "shared-chat-secret-0000000000000000"
        errors = self._validation_errors(
            COMMUNITY_CHAT_ADAPTER_URL="https://chat.mlai.au:3100/membership",
            COMMUNITY_CHAT_ADAPTER_TOKEN=shared_secret,
            COMMUNITY_CHAT_EMAIL_CODE_PEPPER=shared_secret,
            COMMUNITY_CHAT_EMAIL_CODE_DELIVERY_SECRET="short",
        )

        self.assertIn(
            "COMMUNITY_CHAT_ADAPTER_URL must use a private or loopback IP address.",
            errors,
        )
        self.assertIn(
            "COMMUNITY_CHAT_ADAPTER_URL must be a credential-free private HTTP URL on port 3100.",
            errors,
        )
        self.assertIn(
            "COMMUNITY_CHAT_EMAIL_CODE_DELIVERY_SECRET must contain at least 32 characters in production.",
            errors,
        )
        self.assertIn(
            "MLAI Chat email and membership-adapter secrets must be independent.",
            errors,
        )

    def test_system_mail_requires_separate_credentials_and_sender(self):
        for name in ("SYSTEM_EMAIL_RESEND_API_KEY", "SYSTEM_EMAIL_RESEND_WEBHOOK_SECRET", "MLAI_SYSTEM_FROM_EMAIL"):
            with self.subTest(setting=name):
                self.assertIn(f"{name} is required in production.", self._validation_errors(**{name: ""}))
        errors = self._validation_errors(RESEND_API_KEY="synthetic-system-key")
        self.assertIn("SYSTEM_EMAIL_RESEND_API_KEY must be a separate key from RESEND_API_KEY.", errors)

    def test_command_succeeds_for_valid_prod_urls(self):
        out = StringIO()
        with override_settings(**VALID_PROD_URL_SETTINGS):
            call_command("validate_prod_urls", stdout=out)

        self.assertIn("Production URL settings are valid.", out.getvalue())

    def test_command_fails_for_invalid_prod_urls(self):
        settings = {**VALID_PROD_URL_SETTINGS, "VALLEY_HARNESS_URL": "https://170.64.200.232:8080"}
        with override_settings(**settings):
            with self.assertRaises(CommandError):
                call_command("validate_prod_urls", stdout=StringIO(), stderr=StringIO())

    @patch("core.management.commands.validate_prod_urls.urllib.request.urlopen")
    def test_connectivity_checks_valley_internal_health_with_service_key(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.__enter__.return_value = mock_response
        mock_response.read.return_value = b"{"
        mock_urlopen.return_value = mock_response

        with override_settings(**VALID_PROD_URL_SETTINGS):
            errors = validate_service_url_connectivity(timeout=8)

        self.assertEqual(errors, [])
        content_factory_request = mock_urlopen.call_args_list[0].args[0]
        self.assertEqual(content_factory_request.full_url, "http://10.126.0.4:8000/healthz/ready")
        valley_request = mock_urlopen.call_args_list[1].args[0]
        self.assertEqual(valley_request.full_url, "http://10.126.0.6:8080/internal/healthz")
        self.assertEqual(valley_request.headers["X-api-key"], "valley-key")

    @patch("core.management.commands.validate_prod_urls.urllib.request.urlopen")
    def test_command_can_warn_on_connectivity_failures(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.URLError("connection refused")

        out = StringIO()
        err = StringIO()
        with override_settings(**VALID_PROD_URL_SETTINGS):
            call_command(
                "validate_prod_urls",
                "--check-connectivity",
                "--warn-connectivity",
                stdout=out,
                stderr=err,
            )

        self.assertIn("Production URL settings are valid.", out.getvalue())
        self.assertIn("WARNING: CONTENT_FACTORY_URL is not reachable", err.getvalue())

    # Without this patch the CONTENT_FACTORY_URL leg of the loop dials a
    # private VPC address for real, so the test spent its whole 8s timeout
    # budget in CI before ever reaching the Valley assertion.
    @patch("core.management.commands.validate_prod_urls.urllib.request.urlopen")
    def test_valley_connectivity_requires_service_key(self, mock_urlopen):
        mock_urlopen.return_value = MagicMock()
        settings = {**VALID_PROD_URL_SETTINGS, "VALLEY_HARNESS_API_KEY": "", "INTERNAL_API_KEY": "", "ROO_API_KEY": "", "MLAI_API_KEY": ""}

        with override_settings(**settings):
            errors = validate_service_url_connectivity(timeout=8)

        self.assertTrue(any("VALLEY_HARNESS_URL connectivity check requires" in error for error in errors))

    @patch("core.management.commands.validate_prod_urls.urllib.request.urlopen")
    def test_valley_connectivity_fails_on_http_error(self, mock_urlopen):
        mock_urlopen.side_effect = [
            MagicMock(),
            urllib.error.HTTPError(
                url="http://10.126.0.6:8080/internal/healthz",
                code=401,
                msg="Unauthorized",
                hdrs=None,
                fp=None,
            ),
        ]

        with override_settings(**VALID_PROD_URL_SETTINGS):
            errors = validate_service_url_connectivity(timeout=8)

        self.assertTrue(any("VALLEY_HARNESS_URL health check failed" in error for error in errors))
        self.assertTrue(any("HTTP 401" in error for error in errors))
