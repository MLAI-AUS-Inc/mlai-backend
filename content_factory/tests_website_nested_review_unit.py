from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from .website_contract import WebsiteAuthorityError
from .website_nested_review import (
    authorized_scope, inventory_run_source, publication_enabled, scope_for, setup_public_origin,
    verified_article_target, verify_publication_files, verify_publication_pull, verify_repository,
)


@override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True, ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="tthuynh.com.au")
class NestedReviewScopeTests(SimpleTestCase):
    def setUp(self):
        self.site = SimpleNamespace(organization=SimpleNamespace(domain="tthuynh.com.au"), organization_id=17,
            pk="028819cd-fc9e-4bab-bd56-53261c0a958c", generation=1,
            github_repo="drsamdonegan/huynh-consulting", repository_id=1265229176,
            branch="main", app_root="huynh-site", state="connected")
        self.sha = "1" * 40

    def test_owner_dispatch_and_only_its_pinned_review_operation(self):
        scope = scope_for(self.site)
        self.assertEqual(scope, authorized_scope(self.site, "setup", None, "", dispatch=True))
        self.assertEqual({}, authorized_scope(self.site, "setup", None, self.sha))
        operation = SimpleNamespace(action="workflow", payload={"workflow": "article_system_setup",
            "expected_source_sha": self.sha, "nested_model_led_review": scope})
        self.assertEqual(scope, authorized_scope(self.site, "setup", operation, self.sha))
        self.assertEqual(scope, authorized_scope(self.site, "preview", operation, self.sha))
        for action in ("merge", "publish", "cleanup", "config_write"):
            self.assertEqual({}, authorized_scope(self.site, action, operation, self.sha))
        self.assertEqual({}, authorized_scope(self.site, "setup", operation, "2" * 40))
        operation.payload["workflow"] = "direct_generate"
        self.assertEqual({}, authorized_scope(self.site, "setup", operation, self.sha))

    def test_pilot_cannot_move_to_another_branch_folder_or_repository(self):
        for name, value in {"branch": "preview", "app_root": "site", "repository_id": 17,
                           "github_repo": "another-owner/huynh-consulting", "state": "paused"}.items():
            changed = SimpleNamespace(**{**vars(self.site), name: value})
            self.assertEqual({}, scope_for(changed))
        with self.settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS=""):
            self.assertEqual({}, scope_for(self.site))

    def test_provider_default_branch_must_still_match(self):
        metadata = {"id": self.site.repository_id, "full_name": self.site.github_repo,
                    "default_branch": "main", "archived": False}
        verify_repository(self.site, metadata)
        for field, value in {"default_branch": "release", "archived": True, "id": 12}.items():
            with self.assertRaises(WebsiteAuthorityError):
                verify_repository(self.site, {**metadata, field: value})

    def test_publication_is_independently_enrolled(self):
        self.assertFalse(publication_enabled(self.site))
        with self.settings(ARTICLES_TTHUYNH_SETUP_PUBLISH_ENABLED=True):
            self.assertTrue(publication_enabled(self.site))
            self.site.app_root = "other"
            self.assertFalse(publication_enabled(self.site))

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="founder-fixture-tthuynh-staging.mlai.au",
        ARTICLES_TTHUYNH_FIXTURE_NESTED_REVIEW_ENABLED=True)
    def test_fixture_requires_the_exact_selected_connection_and_persisted_test_marker(self):
        domain = "founder-fixture-tthuynh-staging.mlai.au"
        fixture = SimpleNamespace(**{**vars(self.site), "organization": SimpleNamespace(domain=domain),
            "github_repo": "mlai-adapter-fixtures/mlai-articles-fixture-cohort-tthuynh-20261201", "repository_id": 1479907582})
        with patch("content_factory.models.OrganizationContentConfig.objects.filter") as select:
            persisted = select.return_value.values_list.return_value.first
            persisted.return_value = {"test_organization": {"version": 1, "marked": True}}
            expected = {"app_root": "huynh-site", "branch": "main", "origin": f"https://{domain}", "route": "/articles"}
            self.assertEqual(authorized_scope(fixture, "setup", None, "", dispatch=True), expected)
            self.assertTrue(publication_enabled(fixture))
            select.assert_called_with(organization_id=fixture.organization_id, website_connection_id=fixture.pk)

            select.reset_mock()
            old_copy = SimpleNamespace(**{**vars(fixture), "repository_id": 1479255755,
                "github_repo": "drsamdonegan/mlai-articles-fixture-cohort-tthuynh-20261201"})
            self.assertEqual(scope_for(old_copy), {})
            for key, value in {"app_root": "website", "branch": "test", "repository_id": self.site.repository_id,
                               "github_repo": self.site.github_repo, "state": "paused"}.items():
                with self.subTest(key=key):
                    self.assertFalse(publication_enabled(SimpleNamespace(**{**vars(fixture), key: value})))
            with self.settings(ARTICLES_TTHUYNH_FIXTURE_NESTED_REVIEW_ENABLED=False, ARTICLES_TTHUYNH_SETUP_PUBLISH_ENABLED=True):
                self.assertFalse(publication_enabled(fixture))
            with self.settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS=""):
                self.assertEqual(scope_for(fixture), {})
            select.assert_not_called()

            with self.settings(FOUNDER_TEST_ORGANIZATION_IDS=str(fixture.organization_id)):
                for value in (None, {"test_organization": {"version": 1, "marked": False}},
                              {"test_organization": {"version": True, "marked": True}}):
                    persisted.return_value = value
                    self.assertEqual(authorized_scope(fixture, "setup", None, "", dispatch=True), {})
                    self.assertFalse(publication_enabled(fixture))

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="stolenminutes.app", ARTICLES_TTHUYNH_SETUP_PUBLISH_ENABLED=True)
    def test_enrolled_monorepo_can_review_only_its_selected_website(self):
        site = SimpleNamespace(**{**vars(self.site), "organization": SimpleNamespace(domain="stolenminutes.app"),
            "github_repo": "pranavugore/stolen-minutes", "repository_id": 1421608843, "app_root": "website"})
        grant = authorized_scope(site, "setup", None, "", dispatch=True)
        self.assertEqual(grant, {"branch": "main", "app_root": "website",
            "origin": "https://stolenminutes.app", "route": "/articles"})
        self.assertFalse(publication_enabled(site))
        for key, value in {"app_root": "android", "github_repo": "other/stolen-minutes",
                           "repository_id": 1, "branch": "staging", "state": "disconnected"}.items():
            with self.subTest(key=key):
                self.assertEqual(scope_for(SimpleNamespace(**{**vars(site), key: value})), {})
        with self.settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS=""):
            self.assertEqual(scope_for(site), {})

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="studionarrm.com")
    def test_studio_public_origin_binds_the_enrolled_source_only(self):
        from .website_model_led_setup import review_scope_matches

        site = SimpleNamespace(**{**vars(self.site), "organization": SimpleNamespace(domain="studionarrm.com"),
            "github_repo": "pranavugore/StudioNarrm", "repository_id": 1425348659, "app_root": ""})
        rendering = setup_public_origin(site)
        self.assertEqual(rendering["origin"], "https://studionaarm.com")
        self.assertEqual(scope_for(site), {})
        binding = {"website_connection_id": str(site.pk), "connection_generation": 1,
                   "repository_id": site.repository_id, "domain": site.organization.domain}
        review = {**binding, "public_origin": rendering["origin"]}
        self.assertTrue(review_scope_matches(review, binding, site))
        self.assertFalse(review_scope_matches({**review, "public_origin": "https://unrelated.example"}, binding, site))
        for key, value in {"app_root": "web", "github_repo": "another/StudioNarrm", "state": "paused",
                           "repository_id": 11, "branch": "staging"}.items():
            self.assertEqual(setup_public_origin(SimpleNamespace(**{**vars(site), key: value})), {})
        with self.settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS=""):
            self.assertEqual(setup_public_origin(site), {})

    def test_publish_pull_rechecks_both_shas_repository_and_review_branch(self):
        head_sha = "2" * 40
        run = SimpleNamespace(result={"branch_name": "feature/review"})
        base = {"ref": "main", "sha": self.sha, "repo": {"id": self.site.repository_id}}
        head = {"ref": "feature/review", "sha": head_sha, "repo": {"id": self.site.repository_id}}
        pull = {"html_url": f"https://github.com/{self.site.github_repo}/pull/21", "number": 21,
                "state": "open", "merged": False, "base": base, "head": head}
        with patch("content_factory.website_nested_review.approved_candidate", return_value=(self.sha, head_sha)):
            verify_publication_pull(self.site, run, pull, 21)
            for edit in ({"base": {**base, "sha": head_sha}}, {"head": {**head, "sha": self.sha}},
                         {"head": {**head, "repo": {"id": 7}}}, {"head": {**head, "ref": "other"}},
                         {"number": 22}, {"state": "closed"}):
                with self.subTest(edit=edit), self.assertRaises(WebsiteAuthorityError):
                    verify_publication_pull(self.site, run, {**pull, **edit}, 21)

    def test_publish_diff_checks_root_control_files_and_rename_sources(self):
        good = {"filename": "huynh-site/src/pages/articles/index.astro", "status": "modified"}
        verify_publication_files(self.site, [good, {"filename": ".mlai/site-recipe.json"}])
        for entry in ({"filename": ".github/workflows/changes.yml"},
                      {"filename": "huynh-site-alt/page.astro"},
                      {"filename": "huynh-site/../other/page.astro"},
                      {**good, "status": "renamed", "previous_filename": "README.md"}):
            with self.subTest(entry=entry), self.assertRaises(WebsiteAuthorityError):
                verify_publication_files(self.site, [good, entry])
        with self.assertRaises(WebsiteAuthorityError):
            verify_publication_files(self.site, [good] * 100)

    def test_first_article_requires_the_nested_recipe_and_fresh_deployment_proof(self):
        self.site.verified_sha = self.sha
        identity = {"connection": str(self.site.pk), "generation": 1, "repository": self.site.repository_id,
                    "repo": self.site.github_repo, "branch": "main", "app_root": "huynh-site"}
        contract = {"route_path": "/articles/", "registration_strategy": {"recipe": {"identity": identity}}}
        target = SimpleNamespace(adapter="site_recipe_v2", verified_at=True, source_sha=self.sha, contract=contract)
        self.assertFalse(verified_article_target(self.site, target))
        with (self.settings(ARTICLES_TTHUYNH_SETUP_PUBLISH_ENABLED=True),
                patch("content_factory.website_model_led_setup.verified_target", return_value=False) as proof):
            self.assertFalse(verified_article_target(self.site, target))
            proof.return_value = True
            self.assertTrue(verified_article_target(self.site, target))
            identity["app_root"] = "other"
            self.assertFalse(verified_article_target(self.site, target))

    def test_snapshot_keyed_by_config_digest_needs_the_exact_inventory_run(self):
        from .website_connections import contract_for
        from .website_hosted_build import current_scan_source

        scope = contract_for(self.site)
        discovery = {"discovery_complete": True, "source_sha": self.sha}
        evidence = {**scope, "scan_purpose": "inventory", "repo_head_sha": self.sha,
                    "repository_inventory": discovery}
        run = SimpleNamespace(organization_id=17, status="completed", workflow="repo_scan", result={"result": evidence})
        snapshot = SimpleNamespace(source_sha=self.sha, evidence={"repository_inventory": discovery})
        self.site.scan_snapshots = MagicMock()
        current = self.site.scan_snapshots.filter.return_value.exclude.return_value.filter.return_value
        exact = MagicMock()
        exact.order_by.return_value.first.return_value = None
        fallback = MagicMock()
        fallback.order_by.return_value.first.return_value = snapshot
        current.filter.side_effect = lambda **filters: exact if "run_id" in filters else fallback
        with patch("content_factory.website_connections.scoped_run_contract", return_value=scope), \
                patch("content_factory.website_connections.observed_source_sha", return_value=self.sha), \
                patch("workflow_runs.models.ContentFactoryRun.objects.filter") as find_run:
            find_run.return_value.first.return_value = run
            self.assertEqual(inventory_run_source(self.site, run), self.sha)
            self.assertEqual(current_scan_source(self.site, scan_run_id="scan-run"), self.sha)
            find_run.assert_called_once_with(run_id="scan-run", organization_id=17)
            current.filter.assert_any_call(source_sha=self.sha)
            evidence["app_root"] = "site"
            self.assertIsNone(current_scan_source(self.site, scan_run_id="scan-run"))

    def test_initial_setup_uses_completed_inventory_from_the_selected_folder(self):
        from . import vibe_marketing_views as views
        from .website_connections import contract_for
        from .website_contract import SetupSourceScanRequired

        scope = contract_for(self.site)
        evidence = {**scope, "scan_purpose": "inventory", "scan_scope": "inventory", "scan_complete": True,
                    "repository_inventory": {"discovery_complete": True, "source_sha": self.sha}}
        run = SimpleNamespace(run_id="verified-inventory", organization_id=17, status="completed",
                              workflow="repo_scan", result={"result": evidence})
        config = SimpleNamespace(website_connection=self.site, github_repo=self.site.github_repo)
        self.site.operations = MagicMock()
        self.site.operations.filter.return_value.values_list.return_value.first.return_value = None
        request = SimpleNamespace(data={"articleSurfaceUrl": "/articles"}, user=object(),
                                  headers={"Idempotency-Key": "same-prepare"})
        context = SimpleNamespace(organization=self.site.organization)
        with ExitStack() as stack:
            def fake(name, **kwargs):
                return stack.enter_context(patch.object(views, name, **kwargs))
            fake("_resolve_context_or_response", return_value=(context, None))
            fake("_explicit_company_scope_required_response", return_value=None)
            fake("_get_config", return_value=config)
            fake("_github_repo_company_conflict_response", return_value=None)
            fake("_require_roo_points_for_ai_agent", return_value=(None, 10))
            fake("_article_surface_hint_from_request", return_value=({"route_path": "/articles"}, "none", "/articles"))
            fake("founder_actor_id_for_user", return_value="actor")
            fake("analytics_config_for_content_factory", return_value={})
            fake("analytics_article_manifest", return_value={})
            fake("_mark_roo_points_gate_authorized")
            pending = fake("_store_pending_article_system_setup", side_effect=lambda _, **fields: fields)
            dispatch = fake("_queue_content_factory_run", side_effect=StopIteration)
            stack.enter_context(patch("content_factory.website_connections.scoped_run_contract", return_value=scope))
            stack.enter_context(patch("content_factory.website_hosted_build.current_setup_scan_source", return_value=self.sha))
            find = stack.enter_context(patch("workflow_runs.models.ContentFactoryRun.objects.filter"))
            rows = find.return_value.order_by.return_value
            for source, folder, complete, valid in ((self.sha, "other", True, False), ("b" * 40, "huynh-site", True, False),
                    (self.sha, "huynh-site", False, False), (self.sha, "huynh-site", True, True)):
                evidence.update(app_root=folder, repository_inventory={"source_sha": source, "discovery_complete": complete})
                rows.__getitem__.return_value = [run]
                with self.subTest(source=source, root=folder, complete=complete):
                    with self.assertRaises(StopIteration if valid else SetupSourceScanRequired):
                        views.VibeMarketingArticleSystemSetupView.post.__wrapped__(None, request)
                    if not valid:
                        pending.assert_not_called()
                        dispatch.assert_not_called()
            payload = dispatch.call_args.kwargs["payload"]
            self.assertEqual((payload["scan_run_id"], payload["source_scan_run_id"]), (run.run_id, run.run_id))
            self.assertEqual(payload["client_request_id"], "same-prepare")
            self.site.operations.filter.return_value.values_list.return_value.first.return_value = run.run_id
            find.reset_mock()
            with self.assertRaises(StopIteration):
                views.VibeMarketingArticleSystemSetupView.post.__wrapped__(None, request)
            self.assertEqual(dispatch.call_args.kwargs["payload"], payload)
            find.assert_not_called()
