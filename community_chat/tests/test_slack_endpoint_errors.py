from unittest.mock import MagicMock, patch

from django.db import DatabaseError
from django.test import SimpleTestCase
from rest_framework import status
from rest_framework.test import APIRequestFactory
from slack_sdk.errors import SlackApiError, SlackRequestError

from community_chat.slack_views import SlackDmStartView, SlackUserDirectoryView
from integrations.services.community_bridge.buzz import BuzzBridgeError, BuzzBridgePermanentError
from integrations.services.message_sync.scheduler import BudgetDeferred
from integrations.services.slack_dm_mirror import (
    SlackDmMirrorError,
    SlackDmMirrorUpstreamError,
)


def _slack_api_error(error_code, *, status_code=200, retry_after=None):
    response = MagicMock()
    response.get.side_effect = lambda key, default=None: {
        "error": error_code
    }.get(key, default)
    response.status_code = status_code
    response.headers = (
        {"Retry-After": str(retry_after)} if retry_after is not None else {}
    )
    return SlackApiError("Slack API request failed", response)


class SlackEndpointErrorMappingTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()

    def _request_with_service_error(self, endpoint, exc):
        view_options = {
            "authentication_classes": (),
            "permission_classes": (),
            "throttle_classes": (),
        }
        with patch(
            "community_chat.slack_views.active_grant_for_user",
            return_value=MagicMock(),
        ):
            if endpoint == "directory":
                with patch(
                    "community_chat.slack_views.search_slack_users",
                    side_effect=exc,
                ):
                    request = self.factory.get("/community-chat/slack/users/")
                    return SlackUserDirectoryView.as_view(**view_options)(request)
            with patch(
                "community_chat.slack_views.open_slack_dm",
                side_effect=exc,
            ):
                request = self.factory.post(
                    "/community-chat/slack/dms/",
                    {"slack_user_ids": ["UALICE"]},
                    format="json",
                )
                request.community_chat_public_key = "1" * 64
                request.request_id = "mlai-test-request"
                return SlackDmStartView.as_view(**view_options)(request)

    def test_dm_relay_timeout_is_retryable_and_correlates_with_request_logs(self):
        with self.assertLogs("community_chat.slack_views", level="WARNING") as logged:
            response = self._request_with_service_error(
                "dm_start", BuzzBridgeError("private transport details")
            )
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response["Retry-After"], "2")
        self.assertEqual(response.data["error"], "slack_dm_relay_unavailable")
        self.assertEqual(response.data["request_id"], "mlai-test-request")
        self.assertIn("request_id=mlai-test-request retryable=True", logged.output[0])
        self.assertNotIn("private transport details", str(response.data) + str(logged.output))

    def test_dm_permanent_relay_failure_does_not_offer_a_retry_after(self):
        response = self._request_with_service_error("dm_start", BuzzBridgePermanentError())
        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertNotIn("Retry-After", response)

    def _assert_both_endpoints(self, exception_factory, expected_status, payload):
        for endpoint in ("directory", "dm_start"):
            with self.subTest(endpoint=endpoint):
                response = self._request_with_service_error(
                    endpoint,
                    exception_factory(),
                )
                self.assertEqual(response.status_code, expected_status)
                self.assertEqual(response.data, payload)

    def test_slack_auth_errors_require_reauthorization(self):
        self._assert_both_endpoints(
            lambda: _slack_api_error("invalid_auth"),
            status.HTTP_401_UNAUTHORIZED,
            {"error": "slack_reauthorization_required"},
        )

    def test_slack_rate_limits_preserve_retry_after(self):
        for endpoint in ("directory", "dm_start"):
            with self.subTest(endpoint=endpoint):
                response = self._request_with_service_error(
                    endpoint,
                    _slack_api_error(
                        "ratelimited",
                        status_code=429,
                        retry_after=17,
                    ),
                )
                self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
                self.assertEqual(
                    response.data,
                    {
                        "error": "slack_rate_limited",
                        "retry_after_seconds": 17,
                        "detail": "Slack is busy right now. Try again in 17 seconds.",
                    },
                )
                self.assertEqual(response["Retry-After"], "17")

    def test_our_own_slack_budget_deferral_is_retryable_not_500(self):
        # Prod 19 Nov: users.info inside open_slack_dm was deferred by our
        # Slack budget and surfaced as an uncaught 500.
        for endpoint in ("directory", "dm_start"):
            with self.subTest(endpoint=endpoint):
                response = self._request_with_service_error(
                    endpoint, BudgetDeferred(12)
                )
                self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
                self.assertEqual(
                    response.data,
                    {
                        "error": "slack_rate_limited",
                        "retry_after_seconds": 12,
                        "detail": "Slack is busy right now. Try again in 12 seconds.",
                    },
                )
                self.assertEqual(response["Retry-After"], "12")

    def test_mention_directory_budget_deferral_is_retryable_not_500(self):
        with patch(
            "integrations.services.slack_mention_directory.search_workspace_mentions",
            side_effect=BudgetDeferred(9),
        ):
            request = self.factory.get(
                "/community-chat/slack/users/", {"channel_id": "c1", "q": ""}
            )
            response = SlackUserDirectoryView.as_view(
                authentication_classes=(), permission_classes=(), throttle_classes=()
            )(request)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response["Retry-After"], "9")

    def test_other_slack_api_errors_are_bad_gateway(self):
        self._assert_both_endpoints(
            lambda: _slack_api_error("internal_error", status_code=500),
            status.HTTP_502_BAD_GATEWAY,
            {"error": "slack_upstream_unavailable"},
        )

    def test_slack_sdk_transport_errors_are_bad_gateway(self):
        self._assert_both_endpoints(
            lambda: SlackRequestError("Slack could not be reached"),
            status.HTTP_502_BAD_GATEWAY,
            {"error": "slack_upstream_unavailable"},
        )

    def test_token_refresh_transport_errors_are_bad_gateway(self):
        self._assert_both_endpoints(
            lambda: SlackDmMirrorUpstreamError("Slack token refresh failed"),
            status.HTTP_502_BAD_GATEWAY,
            {"error": "slack_upstream_unavailable"},
        )

    def test_database_errors_are_service_unavailable(self):
        with self.assertLogs("community_chat.slack_views", level="WARNING") as logged:
            self._assert_both_endpoints(
                lambda: DatabaseError("synthetic-secret-database-details"),
                status.HTTP_503_SERVICE_UNAVAILABLE,
                {"error": "slack_storage_unavailable"},
            )
        self.assertEqual(len(logged.output), 2)
        self.assertTrue(all("dependency=database reason=database_unavailable" in item for item in logged.output))
        self.assertNotIn("synthetic-secret", str(logged.output))

    def test_domain_errors_keep_the_existing_validation_contract(self):
        directory = self._request_with_service_error(
            "directory",
            SlackDmMirrorError("Slack is not linked."),
        )
        dm_start = self._request_with_service_error(
            "dm_start",
            SlackDmMirrorError("Slack is not linked."),
        )

        self.assertEqual(directory.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(directory.data, {"slack": "Slack is not linked."})
        self.assertEqual(dm_start.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            dm_start.data,
            {
                "slack": "Slack is not linked.",
                "code": "slack_dm_mirror_error",
                "detail": "Slack is not linked.",
            },
        )


class InteractiveSlackBudgetWaitTests(SimpleTestCase):
    """A member opening a DM waits out a brief shared-budget slot, not longer."""

    def _call(self, side_effect):
        from integrations.services import slack_dm_mirror

        with patch.object(
            slack_dm_mirror, "_call_slack_with_grant_authority", side_effect=side_effect
        ) as call, patch.object(slack_dm_mirror.time, "sleep") as sleep:
            try:
                result = slack_dm_mirror._call_slack_interactive(
                    MagicMock(), "users_info", required_scopes=set(), user="U1"
                )
            except BudgetDeferred as exc:
                result = exc
        return result, call, sleep

    def test_brief_deferral_is_waited_out(self):
        result, call, sleep = self._call([BudgetDeferred(1), {"ok": True}])
        self.assertEqual(result, {"ok": True})
        self.assertEqual(call.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_long_deferral_still_surfaces(self):
        result, call, sleep = self._call([BudgetDeferred(30)])
        self.assertIsInstance(result, BudgetDeferred)
        sleep.assert_not_called()

    def test_waits_are_capped_in_total(self):
        result, call, sleep = self._call([BudgetDeferred(2)] * 5)
        self.assertIsInstance(result, BudgetDeferred)
        self.assertEqual(sleep.call_count, 2)
