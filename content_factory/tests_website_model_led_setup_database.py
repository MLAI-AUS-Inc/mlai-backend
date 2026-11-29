"""An authenticated model-led scan registers a target only after public proof."""

from copy import deepcopy
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from .activation import durable_integration_evidence
from .models import OrganizationContentConfig
from .tests_website_model_led_setup_unit import DOMAIN, HEAD, MERGE, SOURCE, provisional, reviewed_setup
from .website_connections import contract_for
from .website_model_led_setup import MERGE as MERGE_KEY, PROVIDER
from .website_models import WebsiteConnection


@override_settings(ARTICLES_MODEL_LED_READY_ENABLED=True, ROO_API_KEY="fixture-service")
class ModelLedSetupRegistrationTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Recipe fixture", domain=DOMAIN)
        self.site = WebsiteConnection.objects.create(organization=self.org, github_repo="fixture/site",
            repository_id=12, installation_id=37, branch="main")
        self.config = OrganizationContentConfig.objects.create(organization=self.org, website_connection=self.site,
            github_repo=self.site.github_repo)
        scope = contract_for(self.site)
        saved, candidate = reviewed_setup(self.site)
        self.run = ContentFactoryRun.objects.create(organization=self.org, domain=self.org.domain,
            github_repo=self.site.github_repo, run_id="setup-test", workflow="article_system_setup", status="completed",
            approval_state="approved", run_request={**scope, "expected_source_sha": SOURCE}, result=saved)
        target = provisional(candidate, self.site)
        target["verification"][PROVIDER] = {"version": 1, "provider": "github_deployments", "deployment_id": 1,
            "deployment_status_id": 2, "source_sha": MERGE, "branch": self.site.branch, "domain": DOMAIN,
            "url": f"https://{DOMAIN}/", "checked_at": timezone.now().isoformat()}
        self.payload = {**scope, "source_sha": MERGE, "expected_source_sha": MERGE,
            "publish_targets": [target], "default_publish_target_id": target["target_id"]}
        self.url = "/api/content-factory/org/config"
        self.client = APIClient()
        repo = {"id": self.site.repository_id, "full_name": self.site.github_repo}
        self.git = self.enterContext(patch("content_factory.website_static_setup_review.read_bound_repository"))
        self.git.return_value.json.return_value = {"merged": True, "number": 9, "merge_commit_sha": MERGE,
            "head": {"sha": HEAD, "repo": repo}, "base": {"ref": "main", "repo": repo}}
        self.trees = self.enterContext(patch("content_factory.website_static_setup_review.commit_tree_sha", return_value="4" * 40))
        self.enterContext(patch("content_factory.website_static_setup_review.read_head", return_value=MERGE))
        self.enterContext(patch("content_factory.website_connections.verify_repository_head", return_value=MERGE))
        self.fetch = self.enterContext(patch("content_factory.website_live_fetch.fetch_live_route",
            return_value=(b"<!doctype html><html></html>", {"content-type": "text/html"})))

    def _put(self, body):
        return self.client.put(self.url, body, format="json", HTTP_X_API_KEY="fixture-service")

    def test_approved_merge_is_provisional_then_registers_once_and_projects_worker_proof(self):
        query = {"domain": self.org.domain, "github_repo": self.site.github_repo, "model_led_setup_source_sha": MERGE}
        response = self.client.get(self.url, query, HTTP_X_API_KEY="fixture-service")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["model_led_setup_review"]["reviewed_head_sha"], HEAD)
        without_deploy = deepcopy(self.payload)
        del without_deploy["publish_targets"][0]["verification"][PROVIDER]
        self.assertIn(self._put(without_deploy).status_code, (200, 201))
        self.assertIsNone(self.site.targets.get().verified_at)
        self.assertFalse(self.site.operations.filter(action="deployment-verify").exists())
        for _ in range(2):
            response = self._put(self.payload)
            self.assertIn(response.status_code, (200, 201), response.data)
        self.site.refresh_from_db()
        self.config.refresh_from_db()
        row = self.site.targets.get()
        proof = row.contract["verification"]
        self.assertEqual(self.site.operations.filter(action="deployment-verify").count(), 1)
        self.assertEqual(self.site.verified_sha, MERGE)
        self.assertTrue(durable_integration_evidence(self.config, self.site)["publishingVerified"])
        self.assertEqual(proof["operation_id"], str(self.site.operations.get(action="deployment-verify").pk))
        worker = self.client.get(self.url, {"domain": self.org.domain, "github_repo": self.site.github_repo},
                                 HTTP_X_API_KEY="fixture-service")
        self.assertEqual(worker.data["publish_targets"], [row.contract])
        with patch("content_factory.website_connections.verify_repository_native_target"):
            same_verified_target = {**self.payload, "publish_targets": worker.data["publish_targets"]}
            self.assertIn(self._put(same_verified_target).status_code, (200, 201))
            self.assertEqual(self.site.operations.filter(action="deployment-verify").count(), 1)

    def test_forged_worker_promotion_wrong_merge_tree_and_revoked_review_are_refused(self):
        forged = deepcopy(self.payload)
        forged["publish_targets"][0]["verification"]["status"] = "verified"
        with patch("content_factory.website_connections.verify_repository_native_target"):
            self.assertEqual(self._put(forged).status_code, 409)
        wrong = deepcopy(self.payload)
        wrong["publish_targets"][0]["verification"][MERGE_KEY]["tree_sha"] = "5" * 40
        self.assertEqual(self._put(wrong).status_code, 409)
        self.trees.side_effect = ["4" * 40, "5" * 40]
        self.assertEqual(self._put(self.payload).status_code, 409)
        self.trees.side_effect = None
        ContentFactoryRun.objects.filter(pk=self.run.pk).update(approval_state="approval_required")
        self.assertEqual(self._put(self.payload).status_code, 409)
        self.assertFalse(self.site.targets.exists())
        self.fetch.assert_not_called()
