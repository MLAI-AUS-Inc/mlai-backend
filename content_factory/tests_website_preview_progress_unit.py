"""A current preparation may read build progress without creating a preview."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from . import website_preview_progress as progress


class PreviewBuildProgressTests(SimpleTestCase):
    def setUp(self):
        self.connection = SimpleNamespace(pk="11111111-1111-4111-8111-111111111111", generation=7,
            configuration_version=7, state="connected", organization_id=3, repository_id=123,
            github_repo="example/site", branch="main", app_root="")
        self.op = SimpleNamespace(action="prepare", state="pending", generation=7,
            receipt={"child_run_id": "original-child"})
        self.run = SimpleNamespace(status="running", run_request={"website_connection_id": self.connection.pk,
            "connection_generation": 7, "repository_id": 123, "github_repo": "example/site", "branch": "main", "app_root": ""})
        self.payload = {"runId": "original-child", "phase": "building", "builderRunId": "123",
            "url": "https://github.com/service/builder/actions/runs/123",
            "lastProgressAt": "2026-01-01T00:00:00Z", "observedAt": "2026-01-01T00:01:00Z",
            "provider_body": "secret"}
        self.rows = self.enterContext(patch("workflow_runs.models.ContentFactoryRun.objects.filter"))
        self.rows.return_value.first.return_value = self.run
        self.cached = self.enterContext(patch.object(progress.cache, "get", return_value=None))
        self.enterContext(patch.object(progress.cache, "add", return_value=True))
        self.store = self.enterContext(patch.object(progress.cache, "set"))
        self.enterContext(patch.object(progress.cache, "delete"))
        self.enterContext(patch("content_factory.vibe_marketing_views._content_factory_remote_config",
            return_value={"enabled": True, "base_url": "https://worker.example"}))
        self.enterContext(patch("content_factory.vibe_marketing_views._content_factory_headers", return_value={"X-API-Key": "synthetic"}))
        self.get = self.enterContext(patch("integrations.http_client.get",
            return_value=Mock(status_code=200, json=lambda: self.payload)))

    def test_exact_current_child_uses_only_observation_endpoint_and_bounded_fields(self):
        result = progress.prepare_build_progress(self.op, self.connection)
        self.assertEqual(result["phase"], "building")
        self.assertNotIn("secret", str(result))
        self.get.assert_called_once_with("https://worker.example/api/runs/original-child/preview-build-progress",
            headers={"X-API-Key": "synthetic"}, timeout=(3, 6))
        self.rows.assert_called_once_with(run_id="original-child", organization_id=3, workflow="article_system_setup",
            run_request__website_connection_id=self.connection.pk, run_request__connection_generation__in=[7, "7"])
        self.cached.return_value = result
        self.assertEqual(progress.prepare_build_progress(self.op, self.connection), result)
        self.get.assert_called_once()

    def test_old_or_terminal_preparation_and_foreign_child_do_not_contact_worker(self):
        for changed in ("generation", "terminal", "repository", "branch", "child_generation"):
            with self.subTest(changed=changed):
                self.op.generation, self.op.state = 7, "pending"
                self.run.run_request.update(repository_id=123, branch="main", connection_generation=7)
                if changed == "generation":
                    self.op.generation = 6
                elif changed == "terminal":
                    self.op.state = "completed"
                elif changed == "child_generation":
                    self.run.run_request["connection_generation"] = 6
                else:
                    self.run.run_request["repository_id" if changed == "repository" else "branch"] = 456 if changed == "repository" else "other"
                self.assertIsNone(progress.prepare_build_progress(self.op, self.connection))
        self.get.assert_not_called()

    def test_current_string_generation_is_a_valid_original_binding(self):
        self.run.run_request["connection_generation"] = "7"
        self.assertEqual(progress.prepare_build_progress(self.op, self.connection)["phase"], "building")

    def test_old_cf_or_unconfirmed_response_never_falls_back_to_live_preview_get(self):
        for changed in ("old_server", "foreign_run", "unsafe_url", "unknown_phase"):
            with self.subTest(changed=changed):
                self.get.return_value.status_code = 404 if changed == "old_server" else 200
                saved = dict(self.payload)
                if changed == "foreign_run":
                    self.payload["runId"] = "another-child"
                elif changed == "unsafe_url":
                    self.payload["url"] += "?token=secret"
                elif changed == "unknown_phase":
                    self.payload["phase"] = "ready"
                self.assertIsNone(progress.prepare_build_progress(self.op, self.connection))
                self.payload = saved
        self.assertTrue(all(call.args[0].endswith("/preview-build-progress") for call in self.get.call_args_list))


class SetupProgressTests(SimpleTestCase):
    def setUp(self):
        from django.utils import timezone
        self.journey = {"connectionId": "site", "connectionGeneration": 7, "repository": {"id": "5"},
                        "deletionEpoch": 9, "operation": {"action": "prepare", "state": "needs_attention",
                            "receipt": {"setup_run_id": "this", "child_run_id": "this"}}}
        self.state = {"connectionId": "site", "connectionGeneration": 7, "setupRunId": "this",
                      "failureKind": "seed_detail_route_not_rendered", "failedStep": "verify_directory_browser",
                      "articleSurfaceMode": "existing", "articleSurfaceHint": {"route_path": "/journal"},
                      "routePath": "/journal", "error": "failed at its detail URL (/routes/news/item). private"}
        self.run = SimpleNamespace(run_id="this", workflow="article_system_setup", status="blocked",
            run_request={"website_connection_id": "site", "connection_generation": 7, "deletion_epoch": 9,
                         "repository_id": 5}, result={}, current_step="start_hosted_preview",
            created_at=timezone.now(), updated_at=timezone.now())

    def project(self):
        from .website_setup_progress import attach_setup_progress
        self.journey["operation"]["receipt"].pop("setup_progress", None)
        attach_setup_progress(self.journey, self.state, [self.run])
        return self.journey["operation"]["receipt"].get("setup_progress")

    def test_show_the_actual_error_and_safe_paths_for_older_workers(self):
        observed = self.project()
        self.assertEqual(observed["step"], "verify_directory_browser")
        self.assertTrue(observed["detailFailed"])
        self.assertEqual(observed["detailPath"], "/routes/news/item")
        self.assertEqual(observed["listingPath"], "/journal")
        self.assertTrue(observed["existing"])
        self.assertNotIn("private", str(observed))

    def test_strip_untrusted_urls_and_only_show_verified_link_evidence(self):
        self.state.update(error="", previewFailureDetails={"tested_preview_url": "https://preview.example/journal",
            "diagnostics": {"listing_detail_url_path": "/journal/item",
                "tested_seed_detail_url": "https://preview.example/bad/item?key=private"}})
        self.assertEqual(self.project()["detailPath"], "/bad/item")
        self.assertEqual(self.project()["linkedPath"], "/journal/item")
        for unsafe in ("//foreign.test/secret", "/a/../secret", "/path?key=secret", "/path#secret", "https://other.test/a"):
            self.state["previewFailureDetails"]["diagnostics"].update(listing_detail_url_path=unsafe,
                                                                     tested_seed_detail_url="https://other.test/secret")
            self.assertNotIn("detailPath", self.project())
            self.assertNotIn("linkedPath", self.project())

    def test_stale_run_and_moved_repository_never_contribute(self):
        for key in self.run.run_request:
            with patch.dict(self.run.run_request, {key: "old"}):
                self.assertIsNone(self.project())
        self.state["setupRunId"] = "old"
        self.assertNotIn("detailPath", self.project())
        self.journey["operation"]["receipt"]["child_run_id"] = "new"
        self.assertIsNone(self.project())

    def test_summary_reconstructs_bound_stop_despite_a_stale_running_build(self):
        self.state = {}
        self.run.status = "running"
        self.run.current_step = "start_hosted_preview"
        self.run.run_request.update(article_surface_url="/journal", article_surface_mode="existing")
        self.run.result = {"preview_failure_details": {"diagnostics": {
            "seed_detail_verification": {"detail_url_path": "/pages/bad/item"}}}}
        op = self.journey["operation"]
        op.update(updatedAt="2026-06-17T08:00:00+00:00")
        op["receipt"].update(reason_code="SEED_DETAIL_ROUTE_NOT_RENDERED", doctor_repair="queued")
        observed = self.project()
        self.assertEqual(observed["detailPath"], "/pages/bad/item")
        self.assertEqual(observed["step"], "verify_directory_browser")
        self.assertEqual(observed["status"], "blocked")
        self.assertEqual(observed["updatedAt"], op["updatedAt"])
        self.assertEqual(observed["listingPath"], "/journal")
        self.assertTrue(observed["existing"])
        self.assertEqual(self.run.status, "running")
        op["state"] = "running"
        self.assertNotIn("detailFailed", self.project())

    def test_second_build_does_not_reuse_a_previous_failure(self):
        self.run.status = "running"
        self.run.current_step = "prepare_branch"
        self.run.result = {"article_system_setup": {"directory_build_verification": {"build_phase": "adopted_source"}}}
        self.assertEqual(self.project()["buildPhase"], "adopted_source")
        self.run.result["delivery_v1"] = {"setup_build_phase": "branch_repair"}
        self.assertNotIn("buildPhase", self.project())
        self.run.current_step = "prove_directory_publish_surface"
        self.assertEqual(self.project()["buildPhase"], "branch_repair")
        self.assertNotIn("detailFailed", self.project())
        self.assertNotIn("detailPath", self.project())
