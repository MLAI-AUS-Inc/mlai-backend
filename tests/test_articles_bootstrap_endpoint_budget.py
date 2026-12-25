"""Complete endpoint budget, run only in the existing disposable PostgreSQL CI."""
from contextlib import ExitStack
import json
import os
from time import perf_counter
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from content_factory import vibe_marketing_views as views
from content_factory.website_models import WebsiteConnection
from tests.test_content_island_bootstrap import BOOTSTRAP_URL, ContentIslandBootstrapTestCase
from workflow_runs.models import ContentFactoryRun


class BootstrapEndpointBudgetTests(ContentIslandBootstrapTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.website = WebsiteConnection.objects.create(organization=self.organization, authorized_by=self.user,
            github_repo="fixture/site", repository_id=7002, installation_id="7003", branch="main",
            site_url="https://acme.com", verified_sha="a" * 40)
        self.config.website_connection = self.website
        self.config.github_repo = self.website.github_repo
        self.config.github_installation_id = self.website.installation_id
        self.config.save(update_fields=["website_connection", "github_repo", "github_installation_id", "updated_at"])

    def seed_runs(self, count):
        html = "<article>" + "large-review-sentinel " * 90_000 + "</article>"
        ContentFactoryRun.objects.bulk_create([ContentFactoryRun(run_id=f"budget-article-{index}",
            organization=self.organization, domain=self.organization.domain,
            workflow="article_generation", status="completed", run_request={"keyword": f"fixture topic {index}",
                "delivery_mode": "content_only", "delivery_mode_confirmed": True, "saved_article": True},
            result={"review_draft_html": html, "title": f"Fixture article {index}",
                "diagnostics": {"logs": "raw-diagnostic-sentinel " * 10_000},
                "article_body": "raw-body-sentinel " * 10_000}) for index in range(count)])

    def read_boundaries(self, stack):
        stack.enter_context(patch.dict(os.environ, {"VIBE_BOOTSTRAP_CACHE_SECONDS": "300"}))
        mint = stack.enter_context(patch("integrations.services.github_app.create_installation_access_token",
            side_effect=AssertionError("Bootstrap must not mint GitHub credentials")))
        probe = stack.enter_context(patch("integrations.services.github_app.probe_installation_liveness",
            side_effect=AssertionError("Bootstrap must not probe GitHub")))
        http = stack.enter_context(patch("requests.sessions.Session.request",
            side_effect=AssertionError("Bootstrap must not make HTTP requests")))
        return mint, probe, http

    def serialized(self, stack):
        """Each run that is made ready for an answer. A saved answer makes none ready."""
        return stack.enter_context(patch.object(views, "_serialize_run", wraps=views._serialize_run))

    def test_complete_twenty_four_run_endpoint_cold_and_warm_budget(self):
        self.seed_runs(24)
        samples = []
        with ExitStack() as stack:
            forbidden = self.read_boundaries(stack)
            serialized = self.serialized(stack)
            for index in range(5):
                started = perf_counter()
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(BOOTSTRAP_URL)
                    body = response.content
                elapsed_ms = (perf_counter() - started) * 1000
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(response.data["latestRuns"]), 24)
                self.assertEqual(response["X-MLAI-View"], "summary")
                self.assertEqual(int(response["X-MLAI-Payload-Bytes"]), len(body))
                self.assertNotIn(b"large-review-sentinel", body)
                self.assertNotIn(b"raw-diagnostic-sentinel", body)
                self.assertNotIn(b"raw-body-sentinel", body)
                self.assertLess(len(body), 300_000)
                writes = [query["sql"].split(None, 1)[0].upper() for query in queries
                    if query["sql"].lstrip().upper().startswith(("INSERT ", "UPDATE ", "DELETE "))]
                self.assertEqual(writes, [])
                samples.append({"cache": "cold" if index == 0 else "warm", "bytes": len(body),
                    "sql_count": len(queries), "elapsed_ms": round(elapsed_ms, 2)})
            for boundary in forbidden:
                boundary.assert_not_called()
            self.assertEqual(serialized.call_count, 24)  # once each for the cold request; warm ones reuse the answer
        print(json.dumps({"fixture": "complete bootstrap / 24 persisted large runs", "samples": samples}))
        # With five samples the nearest-rank p95 is the maximum. This CI fixture
        # is regression evidence, not a production latency/support claim.
        self.assertLess(max(sample["elapsed_ms"] for sample in samples), 1000)

    def test_explicit_full_remains_available_without_provider_calls(self):
        self.seed_runs(1)
        with ExitStack() as stack:
            forbidden = self.read_boundaries(stack)
            response = self.client.get(BOOTSTRAP_URL + "?view=full")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["X-MLAI-View"], "full")
            self.assertIn("raw-diagnostic-sentinel", response.data["latestRuns"][0]["diagnostics"]["logs"])
            # The article has a page of its own, so its copies on the run stay out here too.
            self.assertNotIn(b"large-review-sentinel", response.content)
            for boundary in forbidden:
                boundary.assert_not_called()

    def test_warm_cached_payload_still_reads_the_current_website(self):
        with ExitStack() as stack:
            forbidden = self.read_boundaries(stack)
            first = self.client.get(BOOTSTRAP_URL)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.data["websiteStatus"]["connectionGeneration"], self.website.generation)
            serialized = self.serialized(stack)
            WebsiteConnection.objects.filter(pk=self.website.pk).update(generation=self.website.generation + 1)
            second = self.client.get(BOOTSTRAP_URL)
            self.assertEqual(second.status_code, 200)
            self.assertEqual(second.data["websiteStatus"]["connectionGeneration"], self.website.generation + 1)
            capabilities = stack.enter_context(patch.object(views, "_article_capabilities_for_context",
                wraps=views._article_capabilities_for_context))
            self.assertEqual(self.client.get(BOOTSTRAP_URL).status_code, 200)
            capabilities.assert_called_once()  # what a founder may ask for is worked out each time
            serialized.assert_not_called()
            for boundary in forbidden:
                boundary.assert_not_called()

    def test_draft_window_reuses_identical_loaded_versions_and_refreshes_changed_rows(self):
        from datetime import timedelta
        from django.utils import timezone
        from content_factory.bootstrap_run_lifetime import release_projection_runs
        self.seed_runs(24)
        loaded = views._latest_runs_for_org(self.organization, config=self.config)
        try:
            selected, owned = views._article_draft_run_window(self.organization, scan_limit=20, loaded_runs=loaded)
            self.assertEqual(len(selected), 20)
            self.assertEqual(owned, [])
            self.assertTrue(all(any(run is original for original in loaded) for run in selected))
            changed = selected[-1]
            ContentFactoryRun.objects.filter(pk=changed.pk).update(result={"title": "Updated draft fixture"},
                updated_at=timezone.now() + timedelta(seconds=1))
            selected, owned = views._article_draft_run_window(self.organization, scan_limit=20, loaded_runs=loaded)
            try:
                self.assertEqual(len(owned), 1)
                self.assertEqual(owned[0].pk, changed.pk)
                self.assertEqual(owned[0].result["title"], "Updated draft fixture")
                self.assertIsNot(owned[0], changed)
                self.assertIs(selected[0], owned[0])
            finally:
                release_projection_runs(owned)
        finally:
            release_projection_runs(loaded)

    def test_a_saved_answer_is_used_until_a_run_ends(self):
        self.seed_runs(1)
        with ExitStack() as stack:
            forbidden = self.read_boundaries(stack)
            serialized = self.serialized(stack)
            for answers in range(2):
                self.assertEqual(self.client.get(BOOTSTRAP_URL).status_code, 200)
                self.assertEqual(serialized.call_count, 1)
            run = ContentFactoryRun.objects.get(run_id="budget-article-0")
            run.status = "failed"
            run.save(update_fields=["status", "updated_at"])
            answer = self.client.get(BOOTSTRAP_URL)
            self.assertEqual(answer.status_code, 200)
            self.assertEqual(answer.data["latestRuns"][0]["status"], "failed")
            self.assertEqual(serialized.call_count, 2)
            for boundary in forbidden:
                boundary.assert_not_called()
