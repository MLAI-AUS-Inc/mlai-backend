"""Billing words, article dispatch and the week's article numbers, without a database."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from .website_contract import WebsiteAuthorityError


class BillingClarityTests(SimpleTestCase):
    def test_bootstrap_byte_header_matches_canonical_json(self):
        from .vibe_marketing_views import _timed_vibe_response
        from rest_framework.renderers import JSONRenderer
        import time
        payload = {"startup": "Melbourne café", "points": 0}
        response = _timed_vibe_response(payload, started_at=time.perf_counter(), metric_name="vibe_bootstrap")
        self.assertNotIn("X-MLAI-Payload-Bytes", response)
        response.accepted_renderer = JSONRenderer()
        response.accepted_media_type = "application/json"
        response.renderer_context = {}
        response.render()
        self.assertEqual(int(response["X-MLAI-Payload-Bytes"]), len(response.content))
        self.assertEqual(response.content, JSONRenderer().render(payload))

    def test_account_balance_is_named(self):
        from .billing import build_roo_points_payload
        payload = build_roo_points_payload(domain="customer.test", action="article_generation", current_balance=2,
            account_email="sam@example.test", other_founder_has_points=True)
        # The masked account stays in its own key; the sentence names numbers only.
        self.assertEqual(payload["signed_in_account"], "s***@example.test")
        self.assertTrue(payload["message"].startswith("This article uses 12 points. You have 2."))
        self.assertNotIn("@", payload["message"])
        self.assertTrue(payload["other_founder_has_points"])

    def test_company_billing_can_only_charge_a_current_opted_in_founder(self):
        from .company_billing import billing_user_for_organization
        requester, payer = SimpleNamespace(pk=1), SimpleNamespace(pk=2, is_active=True)
        organization = SimpleNamespace(billing_user=None, founder_companies=Mock())
        self.assertIs(billing_user_for_organization(organization, requester), requester)
        organization.billing_user = payer
        organization.founder_companies.filter.return_value.exists.return_value = True
        self.assertIs(billing_user_for_organization(organization, requester), payer)
        organization.founder_companies.filter.return_value.exists.return_value = False
        with self.assertRaises(WebsiteAuthorityError) as error:
            billing_user_for_organization(organization, requester)
        self.assertEqual(error.exception.code, "company_billing_founder_unavailable")


class DispatchOutboxTests(SimpleTestCase):
    def setUp(self):
        from workflow_runs.models import ContentFactoryRun
        lookup = self.enterContext(patch.object(ContentFactoryRun.objects, "filter"))
        lookup.return_value.filter.return_value.first.return_value = None

    def test_unconfirmed_prior_delivery_cannot_refund_on_a_new_http_refusal(self):
        from .dispatch_outbox import dispatch_outcome
        self.assertEqual(dispatch_outcome(401, {"detail": "Unavailable"}), ("pending", True))
        self.assertEqual(dispatch_outcome(401, {}, known_key_outcome="not_received"), ("failed", False))

    def test_an_accepted_run_that_was_cancelled_meanwhile_gives_the_points_back(self):
        from . import dispatch_outbox as outbox
        row = SimpleNamespace(client_request_id="saved-key", organization=SimpleNamespace(domain="fixture.test"),
            payload={"request": {}, "workflow": "article_generation"})
        with patch("content_factory.dispatch_binding.bind_dispatch_token_run"), \
                patch("content_factory.vibe_marketing_views._create_local_run", return_value=SimpleNamespace(status="cancelled")):
            self.assertEqual(outbox._accept_delivery(row, {}, {"run_id": "real-child"}),
                ("failed", "run_cancelled", "real-child"))

    def test_existing_remote_identity_is_adopted_before_new_policy_or_post(self):
        from . import dispatch_outbox as outbox
        row = SimpleNamespace(client_request_id="saved-key", payload={"request": {}, "endpoint": "article"})
        with patch("content_factory.vibe_marketing_views._content_factory_remote_config", return_value={"enabled": True}), \
                patch("content_factory.vibe_marketing_views._lookup_content_factory_dispatch_by_key", return_value=("started", {"run_id": "real-run"})), \
                patch("content_factory.vibe_marketing_views._refresh_article_editorial_payload") as policy, \
                patch.object(outbox, "_accept_delivery", return_value=("delivered", "", "real-run")) as adopt, \
                patch("integrations.http_client.post") as post:
            self.assertEqual(outbox._deliver(row), ("delivered", "", "real-run"))
        policy.assert_not_called()
        post.assert_not_called()
        self.assertTrue(adopt.call_args.kwargs["recovered"])

    def test_fresh_policy_rejection_never_posts_to_worker(self):
        from . import dispatch_outbox as outbox
        from rest_framework.response import Response
        row = SimpleNamespace(client_request_id="saved-key", organization=Mock(), payload={"request": {
            "delivery_mode": "content_only", "delivery_mode_confirmed": True}, "endpoint": "article"})
        with patch("content_factory.vibe_marketing_views._content_factory_remote_config", return_value={"enabled": True}), \
                patch("content_factory.vibe_marketing_views._lookup_content_factory_dispatch_by_key", return_value=("not_received", {})), \
                patch("content_factory.vibe_marketing_views._refresh_article_editorial_payload", return_value=Response({"code": "editorial_policy_changed"}, status=409)), \
                patch("integrations.http_client.post") as post:
            self.assertEqual(outbox._deliver(row), ("pending", "editorial_policy_changed", ""))
        post.assert_not_called()

    def test_exhausted_unknown_delivery_never_authorizes_refund(self):
        from .dispatch_outbox import exhausted_dispatch_outcome
        self.assertEqual(exhausted_dispatch_outcome("unknown"), "awaiting_resolution")
        self.assertEqual(exhausted_dispatch_outcome("not_received"), "failed")
        self.assertEqual(exhausted_dispatch_outcome("started"), "delivered")

    def test_terminal_refusal_is_not_retried(self):
        from .dispatch_outbox import dispatch_outcome
        state, retryable = dispatch_outcome(409, {"code": "dispatch_rejected", "backend_code": "run_cancelled"})
        self.assertEqual(state, "failed")
        self.assertFalse(retryable)

    def test_the_writers_words_become_one_line_without_anything_that_looks_like_a_key(self):
        from .dispatch_outbox import dispatch_failure_details, safe_text
        self.assertEqual(safe_text("no room\n   left", 240), "no room left")
        for key in ("Bearer synthetic.key", "sk-synthetic-key", "ghs_synthetic_key", "token=synthetic", "api_key: synthetic"):
            with self.subTest(key=key):
                self.assertEqual(safe_text(f"refused {key}", 240), "refused [redacted]")
        self.assertEqual((safe_text("x" * 500, 240), safe_text(None, 240)), ("x" * 240, ""))
        _, words = dispatch_failure_details("received_not_started", {"error": "queue full, secret=synthetic"})
        self.assertIn("(queue full, [redacted])", words)

    def test_unknown_transport_outcome_retries_until_budget(self):
        from .dispatch_outbox import retry_delay
        self.assertEqual([retry_delay(attempt) for attempt in range(1, 5)], [60, 120, 300, 600])


class OutcomeMetricsTests(SimpleTestCase):
    def test_runs_of_one_paid_request_count_once(self):
        from .one_click_metrics import summarize_articles
        now = timezone.now()
        data = summarize_articles([
            {"run_id": "original", "organization_id": 7, "status": "failed", "created_at": now,
                "updated_at": now, "run_request": {"roo_points_ledger_id": "12"}, "result": {}},
            {"run_id": "again", "organization_id": 7, "status": "awaiting_approval", "created_at": now,
                "updated_at": now + timedelta(minutes=10), "run_request": {"roo_points_ledger_id": "12"},
                "result": {"content_acceptance_calls": 3}},
        ])
        self.assertEqual((data["articleRuns"], data["articleAttempts"], data["articlesReachingReview"]), (1, 2, 1))

    def test_a_finished_article_tells_how_long_it_took(self):
        from .one_click_metrics import summarize_articles
        now = timezone.now()
        data = summarize_articles([{"status": "completed", "result": {}, "created_at": now,
            "updated_at": now + timedelta(minutes=20)}])
        self.assertEqual(data["articlesReachingReview"], 1)
        self.assertEqual(data["durationSeconds"]["p50"], 1200)

    def test_review_calls_and_the_sweeps_repairs_are_counted(self):
        from .one_click_metrics import summarize_articles
        data = summarize_articles([{"status": "needs_review", "result": {
            "content_acceptance_calls": 4, "reconciliation": {"outcome": "adopted_remote_terminal"}}}])
        self.assertEqual((data["reviewCalls"]["mean"], data["sweepRepairs"]), (4, 1))
