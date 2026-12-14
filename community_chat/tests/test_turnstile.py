"""Database-free request checks with simulated Cloudflare and delivery boundaries."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
import uuid

import requests
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from community_chat import turnstile
from community_chat.views import EmailCodeRequestView
from core.auth_throttles import enforce_chat_email_code_request_limits


ORIGIN = "https://chat.example.com"
ACCEPTED = {"success": True, "action": "chat_email_code", "hostname": "api.example.com"}


@override_settings(
    COMMUNITY_CHAT_EMAIL_CODE_AUTH_ENABLED=True,
    COMMUNITY_CHAT_ALLOWED_ORIGINS=[ORIGIN, "tauri://localhost", "mlaichat://callback"],
    COMMUNITY_CHAT_TURNSTILE_ENABLED=True,
    TURNSTILE_SITE_KEY="synthetic-public",
    TURNSTILE_SECRET="synthetic-private",
    TURNSTILE_HOSTNAMES=["chat.example.com", "api.example.com"],
    TRUSTED_PROXY_HOPS=1,
)
class TurnstileTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(override_settings(CACHES={"default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": str(uuid.uuid4()),
        }}))
        self.verify = self.enterContext(patch("community_chat.turnstile.requests.post"))
        self.verify.return_value.status_code = 200
        self.verify.return_value.json.return_value = ACCEPTED
        self.quota = self.enterContext(patch(
            "community_chat.views.enforce_chat_email_code_request_limits",
            wraps=enforce_chat_email_code_request_limits,
        ))
        self.issue = self.enterContext(patch("community_chat.views.issue_email_code_challenge"))
        now = timezone.now()
        self.issue.return_value = SimpleNamespace(
            id=uuid.uuid4(), created_at=now, expires_at=now + timedelta(minutes=10),
        )
        self.enterContext(patch("community_chat.views._uniform_email_code_delay"))
        self.installation = str(uuid.uuid4())

    def send(self, platform="web", origin=ORIGIN, **extra):
        payload = {
            "email": "member@example.com",
            "client_id": "mlai-chat-" + ("desktop" if platform == "macos" else platform),
            "device": {
                "installation_id": self.installation,
                "platform": platform,
                "public_key": "79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
            },
            **extra,
        }
        request = APIRequestFactory().post(
            "/api/v1/community-chat/auth/email-code/request/", payload, format="json",
            HTTP_ORIGIN=origin, HTTP_X_FORWARDED_FOR="203.0.113.1, 192.0.2.1",
        )
        return EmailCodeRequestView.as_view()(request)

    def assert_blocked(self, response, error, status=403):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.data, {"error": error})
        self.quota.assert_not_called()
        self.issue.assert_not_called()

    @override_settings(COMMUNITY_CHAT_TURNSTILE_ENABLED=False)
    def test_disabled_keeps_existing_login_and_signup_contract(self):
        self.assertEqual(self.send().status_code, 202)
        self.assertEqual(self.send(email="new@example.com", onboarding_version=1).status_code, 202)
        self.assertEqual(self.issue.call_count, 2)
        self.assertEqual(self.quota.call_count, 2)
        self.verify.assert_not_called()

    def test_required_for_all_clients_and_signup_before_consuming_quota(self):
        for platform, origin in (("web", ORIGIN), ("macos", "tauri://localhost"), ("ios", ""), ("android", "")):
            with self.subTest(platform=platform):
                self.assert_blocked(self.send(platform, origin), "turnstile_required")
        self.assert_blocked(self.send(turnstile_token="", onboarding_version=1), "turnstile_required")
        self.verify.assert_not_called()

    @override_settings(COMMUNITY_CHAT_TURNSTILE_LEGACY_NATIVE_SIGNIN=True)
    def test_legacy_native_can_only_request_signin_even_if_it_asks_to_sign_up(self):
        for platform, origin in (("macos", "tauri://localhost"), ("ios", ""), ("android", "mlaichat://callback")):
            with self.subTest(platform=platform):
                self.quota.reset_mock()
                self.issue.reset_mock()
                response = self.send(platform, origin, email=f"{platform}@example.com", onboarding_version=1)
                self.assertEqual(response.status_code, 202)
                self.assertEqual(self.issue.call_args.kwargs["onboarding_version"], 0)
                self.quota.assert_called_once()
                self.verify.assert_not_called()
                self.assertEqual(self.send(platform, origin, email=f"{platform}@example.com").status_code, 429)
                self.issue.assert_called_once()

    @override_settings(COMMUNITY_CHAT_TURNSTILE_LEGACY_NATIVE_SIGNIN=True)
    def test_web_and_capable_native_still_require_proof_in_compatibility_mode(self):
        self.assert_blocked(self.send(), "turnstile_required")
        self.assert_blocked(self.send("macos", ORIGIN), "turnstile_required")
        for platform, origin in (("macos", "tauri://localhost"), ("ios", ""), ("android", "")):
            with self.subTest(platform=platform):
                self.assert_blocked(self.send(platform, origin, turnstile_supported=True), "turnstile_required")
                self.assert_blocked(self.send(platform, origin, turnstile_token=""), "turnstile_required")
                self.assert_blocked(self.send(platform, origin, turnstile_token=" "), "turnstile_invalid")
        response = self.send("ios", "", onboarding_version=1, turnstile_supported=True, turnstile_token="proof")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.issue.call_args.kwargs["onboarding_version"], 1)
        self.verify.assert_called_once()

    def test_bad_tokens_and_origins_fail_locally(self):
        for token in (True, ["unexpected"], 3, " ", "trailing ", "x" * 2049, "a\nb"):
            with self.subTest(token_type=type(token)):
                self.assert_blocked(self.send(turnstile_token=token), "turnstile_invalid")
        self.assertEqual(self.send(origin="https://other.example.com", turnstile_token="ok").status_code, 403)
        self.verify.assert_not_called()

    def test_action_and_hostname_must_match_and_success_must_be_true(self):
        for override in (
            {"action": "signup"}, {"action": None}, {"hostname": "sub.api.example.com"},
            {"hostname": "api.example.com.evil.test"}, {"hostname": None},
            {"success": False, "error-codes": ["timeout-or-duplicate"]},
        ):
            with self.subTest(override=override):
                self.verify.return_value.json.return_value = {**ACCEPTED, **override}
                self.assert_blocked(self.send(turnstile_token="invalid"), "turnstile_invalid")

    def test_provider_failures_do_not_send_or_echo_diagnostics(self):
        for payload in (None, [], {}, {"success": "true"}, {"success": True, "error-codes": 1},
                        {"success": False, "error-codes": ["internal-error"]}):
            self.verify.return_value.json.return_value = payload
            self.assert_blocked(self.send(turnstile_token="invalid"), "turnstile_unavailable", 503)
        self.verify.return_value.json.side_effect = ValueError("invalid JSON")
        self.assert_blocked(self.send(turnstile_token="unreadable"), "turnstile_unavailable", 503)
        self.verify.return_value.status_code = 302
        self.assert_blocked(self.send(turnstile_token="redirect"), "turnstile_unavailable", 503)
        self.verify.side_effect = requests.Timeout("private diagnostics")
        self.assert_blocked(self.send(turnstile_token="timeout"), "turnstile_unavailable", 503)

    def test_misconfiguration_fails_closed(self):
        for values in (
            {"TURNSTILE_HOSTNAMES": []}, {"TURNSTILE_SITE_KEY": ""}, {"TURNSTILE_SECRET": ""},
            {"TURNSTILE_HOSTNAMES": ["*.example.com"]}, {"TURNSTILE_HOSTNAMES": [ORIGIN]},
        ):
            with self.settings(**values):
                self.assert_blocked(self.send(), "turnstile_unavailable", 503)
                self.assert_blocked(self.send(turnstile_token="ok"), "turnstile_unavailable", 503)
        self.verify.assert_not_called()

    @override_settings(TURNSTILE_HOSTNAMES=["localhost", "127.0.0.1"])
    def test_loopback_hosts_require_explicit_configuration_and_local_debug(self):
        with self.settings(DEBUG=False, IS_PRODUCTION_ENV=False):
            self.assertFalse(turnstile.is_configured())
        with self.settings(DEBUG=True, IS_PRODUCTION_ENV=True):
            self.assertFalse(turnstile.is_configured())
        with self.settings(DEBUG=True, IS_PRODUCTION_ENV=False):
            self.assertTrue(turnstile.is_configured())

    def test_fresh_proof_preserves_generic_response_and_original_rate_limits(self):
        response = self.send(turnstile_token="first", onboarding_version=1)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data["status"], "accepted")
        self.assertEqual(response.data["challenge_id"], str(self.issue.return_value.id))
        self.verify.assert_called_once_with(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data={"secret": "synthetic-private", "response": "first", "remoteip": "192.0.2.1"},
            timeout=(2, 4), allow_redirects=False,
        )
        self.assertNotIn("turnstile_token", self.issue.call_args.kwargs)
        self.assertEqual(self.issue.call_args.kwargs["onboarding_version"], 1)
        self.assertEqual(self.send(turnstile_token="second").status_code, 429)
        self.assertEqual(self.quota.call_count, 2)
        self.issue.assert_called_once()

    def test_even_two_siteverify_successes_allow_only_one_send_across_recipients(self):
        self.assertEqual(self.send(turnstile_token="single-use").status_code, 202)
        self.issue.reset_mock()
        self.quota.reset_mock()
        replay = self.send("ios", "", email="another@example.com", turnstile_token="single-use")
        self.assert_blocked(replay, "turnstile_invalid")
        self.assertEqual(self.send("ios", "", email="another@example.com", turnstile_token="fresh").status_code, 202)

    @patch("community_chat.turnstile.cache.add", side_effect=OSError)
    def test_unavailable_replay_cache_fails_closed(self, _add):
        self.assert_blocked(self.send(turnstile_token="accepted"), "turnstile_unavailable", 503)
