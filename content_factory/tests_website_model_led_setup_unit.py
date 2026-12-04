"""Review and public proof must identify the same bound recipe."""

from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from . import website_model_led_setup as model_led
from .website_connections import _verified_setup_run_base, contract_for
from .website_contract import WebsiteAuthorityError


SOURCE, HEAD, MERGE = "1" * 40, "2" * 40, "3" * 40
DOMAIN = "fixture.example.test"


def reviewed_setup(site):
    scope = contract_for(site)
    declared = {"kind": model_led.ADAPTER, "routes": {"listing": "/articles/", "detail": "/articles/featured/{slug}"},
                "steps": [{"op": "upsert_json", "path": "app/articles.json"}]}
    proof = {"proof_id": "7" * 32, "recipe_sha256": model_led._digest(declared), "candidate_sha256": "8" * 64,
             "success": True, "findings": [], "points": dict.fromkeys(model_led.POINTS, True)}
    recipe = {**declared, "source_sha": SOURCE, "pinned": {}, "edited": [], "proof": proof,
              "identity": {"connection": str(site.pk), "repository": site.repository_id, "generation": site.generation,
                           "repo": site.github_repo, "branch": site.branch, "app_root": site.app_root}}
    recipe["recipe_sha256"] = model_led._digest(recipe)
    marker = {"kind": "artifact_digest", "value": recipe["recipe_sha256"],
              "meta_name": "mlai-artifact-digest", "schema_version": 1}
    target = {"target_id": "site-recipe-" + sha256(recipe["recipe_sha256"].encode()).hexdigest()[:16],
              "kind": model_led.ADAPTER, "delivery_adapter": model_led.ADAPTER, "source": "scaffold",
              "publish_capability": "direct", "content_path_pattern": "app/articles.json",
              "route_path": declared["routes"]["listing"], "route_template": declared["routes"]["detail"],
              "registration_strategy": {"recipe": recipe}, "metadata_strategy": {},
              "live_marker": marker, "contract": {"live_marker": marker},
              "verification": {"status": "awaiting_live_proof"}}
    digest_input = {key: target.get(key) for key in ("target_id", "kind", "delivery_adapter", "content_path_pattern",
                   "route_template", "registration_strategy", "metadata_strategy", "live_marker")}
    target["contract_digest"] = target["contract"]["contract_digest"] = model_led._digest(digest_input)
    ladder = {"tier": model_led.TIER, "outcome": "awaiting_review", "counts_as_published": False,
              "head_sha": HEAD, "source_sha": SOURCE, "recipe": recipe, "result_proof": proof,
              "candidate_publish_target": target, "review_scope": {key: scope[key] for key in (
                  "website_connection_id", "connection_generation", "repository_id", "domain")}}
    result = {"status": "setup_pr_created", "pr_number": 9, "setup_run_id": "setup-test", "source_sha": SOURCE,
              "setup_ladder": ladder}
    result["article_system_setup"] = {**result, "status": "pr_created"}
    return result, target


def provisional(target, site):
    recipe = target["registration_strategy"]["recipe"]
    return {**target, "provisional": True, "verification": {"status": "awaiting_live_proof", "source_sha": MERGE,
        model_led.MERGE: {"setup_run_id": "setup-test", "pr_number": 9, "source_sha": SOURCE,
            "reviewed_head_sha": HEAD, "merge_sha": MERGE, "branch": site.branch, "tree_sha": "4" * 40,
            "recipe_sha256": recipe["recipe_sha256"], "proof_id": recipe["proof"]["proof_id"]}}}


@override_settings(ARTICLES_MODEL_LED_READY_ENABLED=True)
class ModelLedReadyProofTests(SimpleTestCase):
    def setUp(self):
        self.site = SimpleNamespace(pk="site-1", organization_id=7, organization=SimpleNamespace(domain=DOMAIN),
            repository_id=14, github_repo="owner/repo", branch="main", app_root="", state="connected", generation=2)
        result, self.candidate = reviewed_setup(self.site)
        self.run = SimpleNamespace(status="completed", approval_state="approved", run_id="setup-test",
            domain=DOMAIN, github_repo=self.site.github_repo, organization_id=self.site.organization_id,
            workflow="article_system_setup", result=result, run_request={**contract_for(self.site), "expected_source_sha": SOURCE})
        self.target = provisional(self.candidate, self.site)
        self.proof = self.target["verification"][model_led.MERGE]
        self.epoch = self.enterContext(patch("content_factory.website_operations.deletion_epoch", return_value=0))

    def test_code_reviewed_setup_can_merge_exact_head_but_only_after_owner_approval(self):
        self.assertEqual(_verified_setup_run_base(self.run, HEAD, self.site), SOURCE)
        self.assertEqual(_verified_setup_run_base(self.run, MERGE, self.site), "")
        self.run.approval_state = "approval_required"
        self.assertEqual(_verified_setup_run_base(self.run, HEAD, self.site, automatic_approval=True), "")
        self.run.status = "approval_required"
        for result in (self.run.result, self.run.result["article_system_setup"]):
            result["status"] = "code_review_ready"
        self.assertEqual(model_led.reviewed_base(self.run, HEAD, self.site, review_pending=True), SOURCE)

    @override_settings(ARTICLES_MODEL_LED_READY_ENABLED=False, ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True,
                       ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="tthuynh.com.au")
    def test_historical_nested_origin_and_new_split_origin_keep_their_exact_scope(self):
        self.site.organization.domain = self.run.domain = "tthuynh.com.au"
        self.site.github_repo = self.run.github_repo = "drsamdonegan/huynh-consulting"
        self.site.repository_id, self.site.app_root = 1265229176, "huynh-site"
        self.run.result, self.candidate = reviewed_setup(self.site)
        self.run.run_request = {**contract_for(self.site), "expected_source_sha": SOURCE}
        self.run.status, self.run.approval_state = "awaiting_approval", "approval_required"
        for result in (self.run.result, self.run.result["article_system_setup"]):
            result["status"] = "preview_ready"
        scope = self.run.result["setup_ladder"]["review_scope"]
        scope["domain"] = "www.tthuynh.com.au"
        self.assertEqual(model_led.reviewed_base(self.run, HEAD, self.site, review_pending=True), SOURCE)
        scope["domain"] = "tthuynh.com.au"
        scope["public_origin"] = "https://www.tthuynh.com.au"
        self.assertEqual(model_led.reviewed_base(self.run, HEAD, self.site, review_pending=True), SOURCE)
        scope["public_origin"] = "https://unverified.tthuynh.com.au"
        self.assertEqual(model_led.reviewed_base(self.run, HEAD, self.site, review_pending=True), "")
        scope.pop("public_origin")
        scope["domain"] = "www.tthuynh.com.au"
        self.site.repository_id += 1
        self.assertEqual(model_led.reviewed_base(self.run, HEAD, self.site, review_pending=True), "")

    def test_independent_recipe_digest_and_stamped_digest_are_both_checked(self):
        self.assertNotEqual(self.proof["recipe_sha256"], self.candidate["registration_strategy"]["recipe"]["proof"]["recipe_sha256"])
        self.assertEqual(_verified_setup_run_base(self.run, HEAD, self.site), SOURCE)
        self.run.result = deepcopy(self.run.result)
        recipe = self.run.result["setup_ladder"]["recipe"]
        recipe["proof"]["recipe_sha256"] = "9" * 64
        recipe["recipe_sha256"] = model_led._digest({key: value for key, value in recipe.items() if key != "recipe_sha256"})
        self.assertEqual(_verified_setup_run_base(self.run, HEAD, self.site), "")

    @override_settings(ARTICLES_MODEL_LED_READY_ENABLED=False, ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True,
                       ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS=DOMAIN)
    def test_pilot_can_review_exact_preview_without_enabling_automatic_ready(self):
        self.assertEqual(model_led.reviewed_base(self.run, HEAD, self.site), "")
        self.run.approval_state = "approval_required"
        self.run.status = "awaiting_approval"
        for result in (self.run.result, self.run.result["article_system_setup"]):
            result["status"] = "preview_ready"
        self.assertEqual(model_led.reviewed_base(self.run, HEAD, self.site, review_pending=True), SOURCE)
        with override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="other.example.test"):
            self.assertEqual(model_led.reviewed_base(self.run, HEAD, self.site, review_pending=True), "")

    def test_old_connection_generation_deleted_scope_and_feature_off_are_rejected(self):
        self.site.generation += 1
        self.assertEqual(_verified_setup_run_base(self.run, HEAD, self.site), "")
        self.site.generation -= 1
        self.epoch.return_value = 1
        self.assertEqual(_verified_setup_run_base(self.run, HEAD, self.site), "")
        self.epoch.return_value = 0
        with override_settings(ARTICLES_MODEL_LED_READY_ENABLED=False):
            self.assertEqual(_verified_setup_run_base(self.run, HEAD, self.site), "")

    def test_public_proof_needs_exact_marker_or_canonical_provider_and_private_files(self):
        find = "content_factory.website_live_fetch.fetch_live_route"
        html = b"<!doctype html><html></html>"
        headers = {"content-type": "text/html"}
        stale = {"version": 1, "provider": "github_deployments", "deployment_id": 4, "deployment_status_id": 10,
                 "source_sha": SOURCE, "domain": DOMAIN, "branch": self.site.branch, "url": f"https://{DOMAIN}/",
                 "checked_at": timezone.now().isoformat()}
        with patch(find, return_value=(html, headers)) as fetch:
            self.target["verification"][model_led.PROVIDER] = stale
            self.assertIsNone(model_led.observe_deployment(self.site, self.target, MERGE))
            self.target["verification"][model_led.PROVIDER] = {**stale, "source_sha": MERGE}
            receipt = model_led.observe_deployment(self.site, self.target, MERGE)
            self.assertTrue(receipt["provider_verified"])
            self.assertTrue(receipt["model_led_privacy_verified"])
            self.assertEqual(fetch.call_args_list[-1].args[0], f"https://{DOMAIN}/.mlai/articles-ledger.json")
            self.assertEqual(fetch.call_args_list[-1].kwargs["expected_status"], 404)
        self.target["verification"].pop(model_led.PROVIDER)
        marked = f'<html><head><meta name="mlai-artifact-digest" content="{self.proof["recipe_sha256"]}"></head></html>'.encode()
        with patch(find, return_value=(marked, headers)):
            receipt = model_led.observe_deployment(self.site, self.target, MERGE)
            self.assertEqual(receipt["deployment_identity"], {"kind": "public_recipe_marker"})
        with patch(find, side_effect=[(marked, headers), (b"", {}),
                WebsiteAuthorityError("deployment_route_unverified", "Private path returned 200.")]):
            self.assertIsNone(model_led.observe_deployment(self.site, self.target, MERGE))
        noindex = {**headers, "x-robots-tag": "noindex"}
        with patch(find, return_value=(marked, noindex)):
            self.assertIsNone(model_led.observe_deployment(self.site, self.target, MERGE))
