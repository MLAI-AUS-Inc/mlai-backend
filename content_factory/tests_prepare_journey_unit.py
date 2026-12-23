"""Replay preparation against the canonical journey, without a database."""
from contextlib import nullcontext, ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase

from . import website_prepare as prepare
from . import website_operations as operations
from .website_journey import project_journey
from .website_connections import contract_for
from . import tests_one_click_operations_unit as fixtures


class FrozenPrepareContextTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("startup_updates.benefits.has_monthly_update_discount", return_value=False))

    @staticmethod
    def rows(*, first=None, exists=False):
        """Replace persistence access while leaving preparation/projection real."""
        rows = MagicMock()
        for method in ("filter", "exclude", "order_by", "select_related", "select_for_update", "prefetch_related", "values_list"):
            getattr(rows, method).return_value = rows
        rows.first.return_value = first
        rows.get.return_value = first
        rows.exists.return_value = exists
        rows.__iter__.side_effect = lambda: iter(())
        rows.__getitem__.return_value = []
        rows.update.return_value = 1
        return rows

    def test_real_frozen_context_reaches_guarded_owner_dispatch(self):
        from dataclasses import FrozenInstanceError
        from django.contrib.auth import get_user_model
        from founder_tools.services import FounderCompanyContext
        from integrations.models import GitHubInstallation
        from integrations.services import github_app
        from organizations.models import Organization
        from workflow_runs.models import ContentFactoryRun
        from .models import OrganizationContentConfig
        from .website_models import WebsiteConnection
        from . import vibe_marketing_views as views

        user = get_user_model()(pk=4, is_active=True, email="founder@example.test")
        organization = Organization(pk=7, domain="fixture.test")
        context = FounderCompanyContext(profile=SimpleNamespace(user=user, companies=self.rows()),
            company=SimpleNamespace(pk=9, id=9, domain="fixture.test"), organization=organization)
        website = WebsiteConnection(organization=organization, authorized_by=user,
            github_repo="fixture/site", repository_id=123, installation_id="4", generation=3,
            configuration_version=2, branch="main", verified_sha="a" * 40)
        config = OrganizationContentConfig(organization=organization, website_connection=website,
            github_repo=website.github_repo)
        op = fixtures.PrepareJourneyTests().operation()
        op.connection, op.connection_id = website, website.pk
        worker_run = SimpleNamespace(run_id="scan-child", status="queued", result={}, save=Mock())
        repo = Mock(status_code=200)
        repo.json.return_value = {"full_name": "fixture/site", "default_branch": "main", "permissions": {"push": True}}
        commit = Mock(status_code=200)
        commit.json.return_value = {"sha": website.verified_sha}
        with ExitStack() as stack:
            stack.enter_context(patch("founder_tools.membership.companies_for_user", return_value=context.profile.companies))
            # All seams below load/store records, call providers, or contact the
            # cache. The frozen context, journey loader/projector, dispatcher,
            # request builder and guarded owner view execute their real code.
            stack.enter_context(patch.object(get_user_model().objects, "get", return_value=user))
            lookup = stack.enter_context(patch.object(views, "get_founder_company_context", return_value=context))
            stack.enter_context(patch.object(views, "_get_config", return_value=config))
            stack.enter_context(patch.object(prepare.transaction, "atomic", side_effect=lambda *a, **kw: nullcontext()))
            stack.enter_context(patch.object(prepare.WebsiteConnectionOperation.objects, "select_for_update", return_value=self.rows(first=op)))
            persistence = stack.enter_context(patch.object(prepare.WebsiteConnectionOperation.objects, "filter", return_value=self.rows()))
            for relation in ("targets", "scan_snapshots", "operations", "repository_mutations"):
                stack.enter_context(patch.object(WebsiteConnection, relation, self.rows()))
            stack.enter_context(patch.object(WebsiteConnection.objects, "select_related", return_value=self.rows(first=website)))
            stack.enter_context(patch.object(WebsiteConnection.objects, "select_for_update", return_value=self.rows(first=website)))
            stack.enter_context(patch.object(Organization.objects, "select_for_update", return_value=self.rows(first=organization)))
            stack.enter_context(patch.object(OrganizationContentConfig.objects, "filter", return_value=self.rows(exists=True)))
            stack.enter_context(patch.object(ContentFactoryRun.objects, "filter", return_value=self.rows()))
            stack.enter_context(patch.object(GitHubInstallation.objects, "filter", return_value=self.rows()))
            stack.enter_context(patch.object(github_app, "probe_installation_liveness", return_value=github_app.INSTALLATION_LIVE))
            stack.enter_context(patch.object(github_app, "create_installation_access_token", return_value=SimpleNamespace(token="synthetic")))
            stack.enter_context(patch.object(github_app, "require_installation_repository_permissions", return_value={"contents": "write", "pull_requests": "write"}))
            stack.enter_context(patch.object(github_app, "_require_installation_profile_permissions", return_value={"workflows": "write", "checks": "read", "statuses": "read"}))
            stack.enter_context(patch.object(views.http_client, "get", side_effect=[repo, commit]))
            stack.enter_context(patch.object(views.http_client, "delete"))
            for method, result in (("get", None), ("set", None), ("add", True), ("delete", None)):
                stack.enter_context(patch.object(views.cache, method, return_value=result))
            queue = stack.enter_context(patch.object(views, "_queue_content_factory_run", return_value=worker_run))
            result = prepare.advance_prepare(op.pk)

        self.assertIs(result, op)
        self.assertEqual(op.state, "pending")
        self.assertEqual(op.receipt.get("child_run_id"), "scan-child")
        self.assertEqual(op.receipt.get("current_step"), "scan")
        queue.assert_called_once()
        self.assertIs(queue.call_args.kwargs["context"], context)
        self.assertEqual(queue.call_args.kwargs["payload"]["slack_user_id"], "mlai_user:4")
        self.assertGreaterEqual(lookup.call_count, 3)
        self.assertTrue(all(call.args[0] is user for call in lookup.call_args_list))
        self.assertNotIn("prepare_user", context.__dict__)
        with self.assertRaises(FrozenInstanceError):
            context.company = SimpleNamespace(pk=10)
        self.assertEqual(persistence.call_args.kwargs["connection__generation"], website.generation)


class PrepareJourneyReplayTests(SimpleTestCase):
    def setUp(self):
        self.op = fixtures.PrepareJourneyTests().operation()
        self.op.connection.configuration_version = 2
        self.op.connection.github_repo = "fixture/site"
        self.op.connection.repository_id = 123
        self.op.connection.installation_id = "4"
        self.op.connection.app_root = ""
        self.op.connection.branch = "main"
        self.op.connection.organization = SimpleNamespace(domain="fixture.test")
        self.config = SimpleNamespace(website_connection=self.op.connection, website_connection_id="website", article_system={})
        self.user = SimpleNamespace(pk=4)
        self.context = SimpleNamespace(company=SimpleNamespace(pk=9), organization=SimpleNamespace(pk=7))
        self.facts = {"access": True, "repository": 123, "inventory": True, "write": True,
            "resolution": {"existence_state": "confirmed", "listing_surface": {"metadata": {"route_path": "/stories"}}}}

    def journey(self, *args, capabilities=None, **kwargs):
        caps = capabilities or {"repositoryAccessVerified": self.facts["access"]}
        return project_journey(company_id=9, domain="fixture.test", website={"status": "connected", "repositoryId": self.facts["repository"],
            "connectionGeneration": 3, "writePolicy": {"allowed": self.facts["write"]}, "verifiedSha": "current"},
            capabilities=caps, discovery={"complete": self.facts["inventory"], "sourceSha": "current", "resolution": self.facts["resolution"]})

    def advance(self, handlers=None, child=None):
        with ExitStack() as stack:
            stack.enter_context(patch.object(prepare, "_claim_prepare", return_value=self.op))
            stack.enter_context(patch.object(prepare, "_prepare_context", return_value=(self.context, self.config, self.user)))
            stack.enter_context(patch.object(prepare, "journey_for_context", side_effect=self.journey))
            stack.enter_context(patch.object(prepare, "_persist_prepare", side_effect=lambda op, **kw: op))
            if child is not None:
                rows = stack.enter_context(patch("workflow_runs.models.ContentFactoryRun.objects.filter"))
                rows.return_value.first.return_value = child
            return prepare.advance_prepare(self.op.pk, handlers=handlers)

    def setup_handler(self, captured):
        def handler(op, context, config, *, user):
            captured.append(prepare._owner_request(op, context, config, "setup", user=user, journey=self.journey()).data)
            return {"run_id": "setup-child"}
        return handler

    def test_talathrive_stale_scan_then_existing_stories_setup(self):
        captured = []
        self.facts["inventory"] = False
        self.advance({"scan": lambda *args, **kwargs: {"run_id": "scan-child"}})
        self.assertEqual(self.op.receipt["child_run_id"], "scan-child")
        self.facts["inventory"] = True
        self.advance({"setup": self.setup_handler(captured)}, SimpleNamespace(status="completed", result={}, workflow="repo_scan"))
        self.assertEqual((captured[0]["article_surface_mode"], captured[0]["article_surface_url"]), ("existing", "/stories"))

    def test_vyavos_existing_articles_setup(self):
        self.facts["resolution"]["listing_surface"] = {"route": "/articles"}
        captured = []
        self.advance({"setup": self.setup_handler(captured)})
        self.assertEqual((captured[0]["article_surface_mode"], captured[0]["article_surface_url"]), ("existing", "/articles"))

    def test_no_blog_creates_articles(self):
        self.facts["resolution"] = {"existence_state": "missing"}
        captured = []
        self.advance({"setup": self.setup_handler(captured)})
        self.assertEqual((captured[0]["article_surface_mode"], captured[0]["article_surface_url"]), ("none", "/articles"))

    def test_legacy_hosted_site_still_dispatches_repository_setup(self):
        setup = Mock(return_value={"run_id": "setup-child"})
        self.advance({"setup": setup, "scan": setup, "verify-access": setup})
        setup.assert_called_once()
        self.assertEqual(self.op.state, "pending")
        self.assertEqual(self.op.receipt["setup_run_id"], "setup-child")

    @staticmethod
    def source_facts_unchanged():
        """The forced re-read of the source finds the inventory it already had."""
        return patch.object(prepare, "_cleanup_retry_journey", side_effect=lambda op, context, config, journey: journey)

    def test_a_restart_that_dropped_its_scan_scans_before_setup(self):
        # mlai.au, 13 Dec 2026: the stored inventory matched the branch head, so a
        # restart told to re-read its source went straight to setup with no scan.
        self.op.payload["source_reverify"] = True
        self.op.receipt.pop("scan_run_id", None)
        scan, setup = Mock(return_value={"run_id": "scan-child"}), Mock(return_value={"run_id": "setup-child"})
        with self.source_facts_unchanged():
            self.advance({"scan": scan, "setup": setup})
        scan.assert_called_once()
        setup.assert_not_called()
        self.assertEqual((self.op.receipt["current_step"], self.op.receipt["scan_run_id"]), ("scan", "scan-child"))

    def test_a_restart_with_its_scan_sets_up_from_that_scan(self):
        self.op.payload["source_reverify"] = True
        self.op.receipt["scan_run_id"] = "fresh-scan"
        captured, scan = [], Mock(return_value={"run_id": "scan-child"})
        self.advance({"scan": scan, "setup": self.setup_handler(captured)})
        scan.assert_not_called()
        self.assertEqual(captured[0]["source_scan_run_id"], "fresh-scan")

    def test_an_example_cleanup_retry_still_sets_up_without_a_new_scan(self):
        self.op.payload.update(source_reverify=True, manual_setup_example_cleanup_retry=True)
        self.op.receipt.pop("scan_run_id", None)
        scan, setup = Mock(return_value={"run_id": "scan-child"}), Mock(return_value={"run_id": "setup-child"})
        with self.source_facts_unchanged():
            self.advance({"scan": scan, "setup": setup})
        scan.assert_not_called()
        setup.assert_called_once()

    def test_stale_hosted_capabilities_offer_repository_setup(self):
        caps = {"repositoryAccessVerified": True, "repositoryWriteVerified": True, "accountAccessVerified": True,
                "canPublishHostedArticle": True, "hostedSite": {"state": "active", "baseUrl": "https://fixture.test/blog/"}}
        journey = self.journey(capabilities=caps)
        self.assertIn("prepare", journey["allowedActions"])
        self.assertIn("setup", journey["allowedActions"])
        self.assertNotIn("canPublishHostedArticle", journey["capabilities"])
        self.assertNotIn("hostedSite", journey["capabilities"])

    def test_verified_access_with_incomplete_repository_stops_after_repeat(self):
        self.facts["repository"] = None
        handler = Mock(return_value={"status": "completed"})
        self.advance({"verify-access": handler})
        self.advance({"verify-access": handler})
        self.assertEqual(self.op.state, "needs_attention")
        self.assertEqual(self.op.receipt["reason_code"], "prepare_no_progress")
        handler.assert_called_once()

    def test_no_allowed_action_records_blocked_step_and_reason(self):
        self.facts["write"] = False
        self.advance()
        self.assertEqual(self.op.receipt["current_step"], "integration")
        self.assertEqual(self.op.receipt["blocked_step"], "integration")
        self.assertIn("Prepare and verify your articles integration.", self.op.receipt["message"])
        self.assertIn("We stopped", self.op.receipt["message"])
        self.assertNotIn(None, self.op.receipt["step_failures"])

    def test_non_retryable_setup_child_is_not_dispatched_again(self):
        self.op.receipt = {"child_run_id": "failed-child", "current_step": "setup"}
        child = SimpleNamespace(status="blocked", result={"error_code": "INVALID_ADAPTER", "retryable": False},
            workflow="article_system_setup", error="The adapter is invalid.")
        handler = Mock()
        self.advance({"setup": handler}, child)
        self.assertEqual(self.op.state, "needs_attention")
        self.assertIn(child.error, self.op.receipt["message"])
        self.assertIn("We stopped", self.op.receipt["message"])
        self.assertEqual(self.op.receipt["user_action"]["run_id"], "failed-child")
        handler.assert_not_called()

    def test_cancelled_prepare_reopens_at_attempt_two(self):
        self.op.pk = uuid4()
        self.op.connection.organization = SimpleNamespace(domain="fixture.test")
        self.op.connection.blockers = []
        self.op.connection.operations = Mock()
        self.op.connection.repository_mutations = Mock()
        self.op.connection.repository_mutations.filter.return_value.values.return_value = []
        self.op.connection.operations.select_for_update.return_value.filter.return_value.first.return_value = self.op
        self.config.organization = self.op.connection.organization
        self.config.github_repo = self.op.connection.github_repo
        with patch("content_factory.website_connections.authority_guard", return_value=nullcontext(self.op.connection)), \
                patch("workflow_runs.models.ContentFactoryRun.objects.filter") as rows, \
                patch("workflow_runs.models.ContentFactoryRun.objects.select_for_update") as locked, \
                patch.object(operations.WebsiteConnectionOperation.objects, "get_or_create", return_value=(Mock(), True)):
            rows.return_value.first.return_value = None
            locked.return_value.filter.return_value.order_by.return_value = []
            rows.return_value.values_list.return_value = []
            operations.cancel_operation(self.config, data={"website_connection_id": str(uuid4()), "connection_generation": 3,
                "operation_id": str(self.op.pk)}, idempotency_key="cancel")
        self.assertEqual(self.op.state, "cancelled")
        self.assertEqual(self.op.receipt["status"], "cancelled_by_user")
        self.assertIsNone(self.op.next_attempt_at)
        with patch.object(prepare, "authority_guard", return_value=nullcontext(self.op.connection)), \
                patch.object(prepare.WebsiteConnectionOperation.objects, "get_or_create", return_value=(self.op, False)), \
                patch.object(prepare.WebsiteConnectionOperation.objects, "filter", return_value=FrozenPrepareContextTests.rows(first=None)):
            prepare.start_prepare(self.config, expected={}, retry=True)
        self.assertEqual(self.op.state, "pending")
        self.assertEqual(self.op.payload["attempt"], 2)

    def test_check_again_keeps_the_setup_child_awaiting_merge(self):
        self.op.state = "needs_user"
        self.op.receipt = {"current_step": "merge", "child_run_id": "existing-pr-child"}
        with patch.object(prepare, "authority_guard", return_value=nullcontext(self.op.connection)), \
                patch.object(prepare.WebsiteConnectionOperation.objects, "get_or_create", return_value=(self.op, False)), \
                patch("workflow_runs.models.ContentFactoryRun.objects.filter", return_value=[]):
            prepare.start_prepare(self.config, expected={}, retry=True)
        self.assertEqual(self.op.receipt["child_run_id"], "existing-pr-child")
        self.assertEqual(self.op.state, "pending")

    def test_ambiguous_routes_require_owner_choice(self):
        self.facts["resolution"] = {"existence_state": "ambiguous", "ranked_candidates": {"listing_surface_candidates": [
            {"route": "/stories"}, {"metadata": {"route_path": "/news"}}]}}
        self.advance({"setup": self.setup_handler([])})
        self.assertEqual(self.op.state, "needs_user")
        self.assertEqual(self.op.receipt["user_action"], {"id": "choose_articles_page", "candidates": ["/stories", "/news"]})

    def test_ambiguous_scan_without_any_listing_page_creates_the_default_page(self):
        """Tiger Tutor (6 Nov 2026): 41 non-retryable "scan the repository" stops."""
        for resolution in ({"existence_state": "ambiguous"},
                {"existence_state": "ambiguous", "listing_surface": {"route": None}, "ranked_candidates": {"listing_surface_candidates": []}}):
            with self.subTest(resolution=resolution):
                self.facts["resolution"] = resolution
                self.assertEqual(prepare._setup_surface(self.config, self.journey()), ("none", "/articles"))

    def test_an_unknown_scan_state_still_asks_for_a_scan(self):
        self.facts["resolution"] = {"existence_state": "unknown"}
        with self.assertRaises(prepare.WebsiteAuthorityError) as raised:
            prepare._setup_surface(self.config, self.journey())
        self.assertEqual(raised.exception.code, "article_surface_unresolved")

    def test_preview_checks_the_current_source_before_dispatch_and_cannot_reuse_an_old_page(self):
        preview = {"version":1, "mode":"existing", "route":"/stories", "source_sha":"a"*40}
        self.op.payload["article_preview"] = preview
        self.config.article_system = {"pending_article_system_setup": {"mode":"existing", "route_path":"/journal"}}
        inventory = {"complete":True, "sourceSha":"a"*40, "resolution":self.facts["resolution"]}
        def request():
            return prepare._owner_request(self.op, self.context, self.config, "setup", user=self.user,
                journey={"discovery":inventory}).data
        with patch("content_factory.website_connections.observed_source_sha", return_value="a"*40) as head:
            data = request()
            self.assertEqual(data["article_surface_url"], "/stories")
            self.assertEqual(data["expected_source_sha"], "a"*40)
            self.assertIs(data["article_preview_required"], True)
            inventory["appRoot"] = "wrong/site"
            with self.assertRaises(prepare.WebsiteAuthorityError):
                request()
            inventory.pop("appRoot")
            head.return_value = "b"*40
            with self.assertRaises(prepare.WebsiteAuthorityError):
                request()

    def test_saved_setup_choice_wins(self):
        self.config.article_system = {"pending_article_system_setup": {"mode": "existing", "route_path": "/journal"}}
        self.assertEqual(prepare._setup_surface(self.config, self.journey()), ("existing", "/journal"))

    def test_forced_access_advances_scan_in_the_same_pass(self):
        self.facts["access"] = False
        self.facts["inventory"] = False
        handler = Mock(return_value={"run_id": "scan-child"})
        with patch("content_factory.vibe_marketing_views._article_capabilities_for_context", return_value={"repositoryAccessVerified": True}):
            self.advance({"scan": handler})
        handler.assert_called_once()
        self.assertEqual(self.op.receipt["current_step"], "scan")

    def test_internal_post_reaches_real_guarded_scan_and_setup_views(self):
        from . import vibe_marketing_views as views
        self.op.connection.pk = uuid4()
        self.config.website_connection_id = self.op.connection.pk
        self.config.github_repo = "fixture/site"
        self.config.organization = self.op.connection.organization
        self.config.save = Mock()
        self.config.refresh_from_db = Mock()
        self.context.profile = SimpleNamespace(user=self.user, companies=Mock())
        self.context.organization.domain = "fixture.test"
        self.context.company.domain = "fixture.test"
        run = SimpleNamespace(run_id="queued-child", status="queued", result={}, save=Mock())
        with ExitStack() as stack:
            for name, result in {
                "get_founder_company_context": self.context, "_get_config": self.config,
                "_github_repo_company_conflict_response": None, "_require_roo_points_for_ai_agent": (None, 0),
                "_supersede_stale_scan_runs": [], "founder_actor_id_for_user": "actor",
                "analytics_config_for_content_factory": {}, "analytics_article_manifest": [],
                "_article_system_setup_run_is_dispatch_blocked": False,
            }.items():
                stack.enter_context(patch.object(views, name, return_value=result))
            stack.enter_context(patch.object(views, "owner_write_guard", side_effect=lambda *a, **kw: nullcontext()))
            stack.enter_context(patch("content_factory.website_views.authority_guard", side_effect=lambda *a, **kw: nullcontext(self.op.connection)))
            stack.enter_context(patch("content_factory.website_views.owner_operation_scope", side_effect=lambda *a, **kw: nullcontext()))
            stack.enter_context(patch("content_factory.website_nested_review.setup_inventory_id", return_value="original-scan"))
            queue = stack.enter_context(patch.object(views, "_queue_content_factory_run", return_value=run))
            for step, view in (("scan", views.VibeMarketingScanView), ("setup", views.VibeMarketingArticleSystemSetupView)):
                request = prepare._owner_request(self.op, self.context, self.config, step, user=self.user, journey=self.journey())
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.query_params, {"company_id": "9"})
                self.assertEqual(request.META, {})
                response = view().post(request)
                self.assertEqual(response.status_code, 202, response.data)
            payload = queue.call_args.kwargs["payload"]
        self.assertEqual(payload["article_surface_mode"], "existing")
        self.assertEqual(payload["article_surface_hint"]["route_path"], "/stories")
        self.assertEqual(self.config.article_system["pending_article_system_setup"]["route_path"], "/stories")

    def _queue_ambiguous_choice(self, *, blocked=False):
        from . import vibe_marketing_views as views
        self.op.connection.pk = uuid4()
        self.op.connection_id = self.config.website_connection_id = self.op.connection.pk
        self.op.connection.operations = Mock()
        self.op.connection.operations.select_for_update.return_value.filter.return_value.first.return_value = self.op
        self.config.github_repo = "fixture/site"
        self.config.organization = self.op.connection.organization
        self.config.requires_review = True
        self.config.save = self.config.refresh_from_db = Mock()
        self.context.profile = SimpleNamespace(user=self.user, companies=Mock())
        self.context.organization.domain = self.context.company.domain = "fixture.test"
        self.op.receipt = {"scan_run_id": "original-scan", "current_step": "setup"}
        self.facts["resolution"] = {"existence_state": "ambiguous", "ranked_candidates": {"listing_surface_candidates": [
            {"route": "/stories"}, {"route": "/news"}]}}
        self.advance({"setup": self.setup_handler([])})
        self.assertEqual(self.op.state, "needs_user")
        run = SimpleNamespace(run_id="direct-choice-child", status="blocked" if blocked else "queued", workflow="article_system_setup", error="Invalid selected-page adapter." if blocked else "",
            organization_id=7, domain="fixture.test", run_request={**contract_for(self.op.connection),
                "operation_id": str(uuid4()), "operation_attempt": 1, "deletion_epoch": 0}, result={"error_code": "INVALID_ADAPTER", "retryable": False} if blocked else {}, save=Mock())
        request = SimpleNamespace(method="POST", META={}, user=self.user,
            query_params={"company_id": "9"}, headers={"Idempotency-Key": "direct-choice"}, data={
                **contract_for(self.op.connection), "company_id": "9", "article_surface_mode": "existing", "article_surface_url": "/stories"})
        def queue_child(**kwargs):
            run.run_request.update(kwargs["payload"])
            # A worker progress callback can commit before queue HTTP returns.
            with patch.object(prepare.WebsiteConnectionOperation.objects, "filter") as rows:
                rows.return_value.update.side_effect = lambda **values: setattr(self.op, "state", values["state"])
                rows.return_value.count.return_value = 1
                prepare.advance_prepares_for_connection(self.op.connection_id)
            premature_dispatch = Mock(return_value={"run_id": "duplicate-child"})
            self.advance({"setup": premature_dispatch})
            premature_dispatch.assert_not_called()
            return run
        with ExitStack() as stack:
            for name, value in {"get_founder_company_context": self.context, "_get_config": self.config,
                "_github_repo_company_conflict_response": None, "_require_roo_points_for_ai_agent": (None, 0),
                "founder_actor_id_for_user": "actor", "analytics_config_for_content_factory": {},
                "analytics_article_manifest": [], "_article_system_setup_run_is_dispatch_blocked": blocked, "_run_start_payload": {"run_id": run.run_id, "status": run.status}}.items():
                stack.enter_context(patch.object(views, name, return_value=value))
            stack.enter_context(patch.object(views, "owner_write_guard", side_effect=lambda *a, **kw: nullcontext()))
            stack.enter_context(patch.object(prepare, "authority_guard", side_effect=lambda *a, **kw: nullcontext(self.op.connection)))
            stack.enter_context(patch("content_factory.website_views.authority_guard", side_effect=lambda *a, **kw: nullcontext(self.op.connection)))
            stack.enter_context(patch("content_factory.website_views.owner_operation_scope", side_effect=lambda *a, **kw: nullcontext()))
            stack.enter_context(patch("content_factory.website_nested_review.setup_inventory_id", return_value="original-scan"))
            rows = stack.enter_context(patch("workflow_runs.models.ContentFactoryRun.objects.filter"))
            rows.return_value.first.return_value = run
            queue = stack.enter_context(patch.object(views, "_queue_content_factory_run", side_effect=queue_child))
            response = views.VibeMarketingArticleSystemSetupView().post(request)
        self.assertEqual(response.status_code, 503 if blocked else 202, response.data)
        self.assertEqual(self.op.receipt.get("child_run_id"), run.run_id)
        self.assertEqual(self.op.receipt["current_step"], "setup")
        self.assertIsNone(self.op.receipt["user_action"])
        queue.assert_called_once()
        return run, queue

    def test_ambiguous_choice_keeps_one_direct_setup_child_through_review_and_merge(self):
        run, queue = self._queue_ambiguous_choice()
        self.advance(child=run)
        self.assertEqual(self.op.receipt["child_run_id"], run.run_id)
        run.status = "awaiting_approval"
        run.result = {"article_system_setup": {"status": "preview_ready", "pr_number": 42}, "pr_number": 42}
        self.advance(child=run)
        self.assertEqual(self.op.state, "needs_user")
        # A required review happens in MLAI Chat, whose Publish merges the PR.
        self.assertEqual(self.op.receipt["user_action"]["id"], "review_setup")
        self.assertEqual(self.op.receipt["user_action"]["run_id"], run.run_id)
        self.assertEqual(self.op.receipt["user_action"]["pr_number"], 42)
        self.assertEqual(self.op.receipt["current_step"], "merge")
        self.assertEqual(self.op.receipt["child_run_id"], run.run_id)
        run.status = "completed"
        run.result["article_system_setup"]["merge_status"] = "merged"
        self.journey = lambda *a, **kw: project_journey(company_id=9, domain="fixture.test", website={"status": "connected", "repositoryId": 123,
            "writePolicy": {"allowed": True}}, capabilities={"repositoryAccessVerified": True, "canGenerateArticle": True}, discovery={"complete": True})
        verify = Mock(return_value={"status": "completed"})
        attempt = self.op.payload.get("attempt", 1)
        self.advance({"verify": verify}, child=run)
        # The merge pass only renews the request identity; the next pass verifies.
        verify.assert_not_called()
        self.assertEqual((self.op.payload["attempt"], self.op.receipt["merged_setup_run_id"]), (attempt + 1, run.run_id))
        self.assertTrue(self.op.payload["source_reverify"])
        # source_reverify re-reads the merged head; the replay journey stands in for it.
        with patch.object(prepare, "_cleanup_retry_journey", side_effect=lambda op, context, config, journey: journey):
            self.advance({"verify": verify}, child=run)
        verify.assert_called_once()
        self.assertNotIn("child_run_id", self.op.receipt)
        queue.assert_called_once()

    def test_late_approval_success_clears_parent_error_and_reuses_exact_setup_pr(self):
        from . import vibe_marketing_views as views
        from .website_contract import WebsiteAuthorityError

        run, queue = self._queue_ambiguous_choice()
        prepare.prepare_failure(self.op, "setup", WebsiteAuthorityError(
            "setup_approval_unavailable", "Setup approval response was unavailable.", retryable=True))
        previous_failures = dict(self.op.receipt["step_failures"])
        original_window = self.op.receipt["transient_started_at"]
        self.op.receipt.update(failure={"code": "setup_approval_unavailable"},
            failure_fingerprint="original-fingerprint", failure_occurrence_id="original-occurrence")
        run.status, run.approval_state = "completed", "approved"
        run.result = {"status": "pr_created", "pr_number": 42,
            "article_system_setup": {"status": "pr_created", "pr_number": 42}}

        with patch.object(views.VibeMarketingRunControlView, "post") as control, \
                patch.object(views, "_attempt_setup_publish_merge") as merge:
            self.advance(child=run)

        self.assertEqual(self.op.state, "needs_user")
        self.assertEqual(self.op.receipt["child_run_id"], run.run_id)
        self.assertEqual(self.op.receipt["current_step"], "merge")
        self.assertEqual(self.op.receipt["user_action"]["pr_number"], 42)
        self.assertEqual(self.op.receipt["user_action"]["run_id"], run.run_id)
        self.assertEqual(self.op.receipt.get("reason_code"), "")
        self.assertFalse(self.op.receipt.get("retryable"))
        self.assertEqual(self.op.receipt["step_failures"], previous_failures)
        self.assertEqual(self.op.receipt["transient_started_at"], original_window)
        self.assertNotIn("failure", self.op.receipt)
        self.assertEqual(self.op.receipt["resolved_setup_approval"]["failure_occurrence_id"], "original-occurrence")
        self.assertNotIn("unavailable", self.op.receipt["message"])
        control.assert_not_called()
        merge.assert_not_called()
        queue.assert_called_once()

    def test_late_approval_cannot_clear_error_for_another_binding_or_unapproved_pr(self):
        from copy import deepcopy
        from .website_contract import WebsiteAuthorityError

        run, _ = self._queue_ambiguous_choice()
        prepare.prepare_failure(self.op, "setup", WebsiteAuthorityError(
            "setup_approval_unavailable", "Setup approval response was unavailable.", retryable=True))
        receipt, request = deepcopy(self.op.receipt), deepcopy(run.run_request)
        run.result = {"status": "pr_created", "pr_number": 42,
            "article_system_setup": {"status": "pr_created", "pr_number": 42}}
        for changed in ("generation", "repository_id", "github_repo", "branch", "app_root", "unapproved", "child", "parent"):
            with self.subTest(changed=changed):
                self.op.receipt = deepcopy(receipt)
                run.run_request = deepcopy(request)
                run.status, run.approval_state = "completed", "approved"
                self.op.generation = self.op.connection.generation
                if changed == "generation":
                    run.run_request["connection_generation"] -= 1
                elif changed in {"repository_id", "github_repo", "branch", "app_root"}:
                    run.run_request[changed] = 456 if changed == "repository_id" else "another"
                elif changed == "unapproved":
                    run.approval_state = "approval_required"
                elif changed == "parent":
                    self.op.generation -= 1
                else:
                    self.op.receipt["child_run_id"] = "another-child"
                self.advance(child=run)
                self.assertEqual(self.op.receipt["reason_code"], "setup_approval_unavailable")
                self.assertNotIn("resolved_setup_approval", self.op.receipt)

    def test_late_approval_advances_existing_automatic_pr_to_waiting_on_checks(self):
        from . import vibe_marketing_views as views
        from .website_contract import WebsiteAuthorityError

        run, queue = self._queue_ambiguous_choice()
        self.config.requires_review = False
        prepare.prepare_failure(self.op, "setup", WebsiteAuthorityError(
            "setup_approval_unavailable", "Setup approval response was unavailable.", retryable=True))
        run.status, run.approval_state = "completed", "approved"
        run.result = {"status": "pr_created", "pr_number": 42,
            "article_system_setup": {"status": "pr_created", "pr_number": 42}}
        with patch.object(views.VibeMarketingRunControlView, "post") as control, \
                patch.object(views, "_attempt_setup_publish_merge", return_value={"outcome": "waiting"}) as merge:
            self.advance(child=run)
        self.assertEqual((self.op.state, self.op.receipt["current_step"]), ("pending", "merge"))
        self.assertEqual(self.op.receipt["reason_code"], "")
        self.assertEqual(self.op.receipt["child_run_id"], run.run_id)
        self.assertIsNone(self.op.receipt["user_action"])
        self.assertIsNotNone(self.op.next_attempt_at)
        merge.assert_called_once_with(run=run, context=self.context, automatic=True)
        control.assert_not_called()
        queue.assert_called_once()

    def test_blocked_direct_choice_reports_its_child_failure_without_new_setup(self):
        run, queue = self._queue_ambiguous_choice(blocked=True)
        self.advance(child=run)
        self.assertEqual(self.op.state, "needs_attention")
        self.assertEqual(self.op.receipt["reason_code"], "INVALID_ADAPTER")
        self.assertEqual(self.op.receipt["user_action"]["run_id"], run.run_id)
        queue.assert_called_once()

    def test_woken_prepare_adopts_saved_direct_child_before_any_setup_dispatch(self):
        self.op.connection.pk = uuid4()
        self.op.connection_id = self.config.website_connection_id = self.op.connection.pk
        self.op.receipt = {"current_step": "setup", "reason_code": "articles_page_choice_required",
            "user_action": {"id": "choose_articles_page", "candidates": ["/stories", "/news"]}}
        self.config.article_system = {"pending_article_system_setup": {"mode": "existing", "route_path": "/stories",
            "setup_run_id": "saved-direct-child", "status": "queued"}}
        child = SimpleNamespace(run_id="saved-direct-child", status="queued", workflow="article_system_setup", domain="fixture.test",
            organization_id=7, run_request={**contract_for(self.op.connection), "article_surface_hint": {"route_path": "/stories"}}, result={})
        dispatch = Mock(return_value={"run_id": "duplicate-child"})
        self.advance({"setup": dispatch}, child=child)
        self.assertEqual(self.op.receipt["child_run_id"], child.run_id)
        dispatch.assert_not_called()

    def test_saved_direct_child_cannot_borrow_another_scope(self):
        self.op.connection.pk = uuid4()
        self.op.connection_id = self.config.website_connection_id = self.op.connection.pk
        self.op.receipt = {"user_action": {"id": "choose_articles_page", "candidates": ["/stories"]}}
        self.config.article_system = {"pending_article_system_setup": {"mode": "existing", "route_path": "/stories", "setup_run_id": "child"}}
        valid = dict(run_id="child", status="queued", workflow="article_system_setup", domain="fixture.test", organization_id=7,
            run_request={**contract_for(self.op.connection), "article_surface_hint": {"route_path": "/stories"}}, result={})
        for changed in ({"organization_id": 8}, {"domain": "other.test"}, {"workflow": "article_generation"},
                {"run_request": {**valid["run_request"], "connection_generation": 2}},
                {"run_request": {**valid["run_request"], "repository_id": 456}},
                {"run_request": {**valid["run_request"], "website_connection_id": str(uuid4())}},
                {"run_request": {**valid["run_request"], "domain": "other.test"}}):
            with self.subTest(changed=changed), patch("workflow_runs.models.ContentFactoryRun.objects.filter") as rows:
                rows.return_value.first.return_value = SimpleNamespace(**{**valid, **changed})
                self.assertIsNone(prepare._selected_setup_child(self.op, self.config))


class SourceChangedRepinTests(SimpleTestCase):
    """A11: a moved head re-reads the current source instead of stopping (MLAI's own site, 18 Nov 2026)."""

    def setUp(self):
        self.replay = PrepareJourneyReplayTests()
        self.replay.setUp()
        self.op = self.replay.op
        self.op.payload.update(attempt=1)
        self.op.receipt = {"scan_run_id": "old-scan", "setup_run_id": "old-setup", "completed_steps": ["scan"]}

    def moved(self):
        from .website_contract import WebsiteAuthorityError
        return Mock(side_effect=WebsiteAuthorityError("website_source_changed",
            "The repository changed since this verification. Verify the current source again."))

    def test_the_backend_lower_case_code_restarts_from_a_fresh_scan(self):
        self.replay.advance({"setup": self.moved()})
        self.assertEqual(self.op.state, "pending")
        self.assertIsNotNone(self.op.next_attempt_at)
        self.assertTrue(self.op.payload["source_reverify"])
        self.assertEqual(self.op.payload["attempt"], 2)
        self.assertEqual(self.op.receipt["current_step"], "scan")
        self.assertEqual(self.op.receipt["failure_class"], "waiting")
        self.assertEqual(self.op.receipt["source_repins"], 1)
        for stale in ("scan_run_id", "setup_run_id", "completed_steps"):
            self.assertNotIn(stale, self.op.receipt)
        self.assertIsNone(self.op.receipt["user_action"])

    def test_missing_setup_scan_uses_bounded_rescan_then_names_blocking_action(self):
        from .website_contract import SetupSourceScanRequired

        with patch.object(prepare, "_repin_to_current_source", return_value=True) as refresh:
            prepare.prepare_failure(self.op, "setup", SetupSourceScanRequired())
            self.assertEqual(refresh.call_count, 1)
        with patch.object(prepare, "_repin_to_current_source", return_value=False):
            prepare.prepare_failure(self.op, "setup", SetupSourceScanRequired())
        self.assertEqual(self.op.state, "needs_user")
        self.assertIsNone(self.op.next_attempt_at)
        self.assertEqual(self.op.receipt["user_action"]["id"], "scan")

    def test_missing_worker_scan_rechecks_then_prefers_this_attempt_over_pending_config(self):
        from . import vibe_marketing_views as views
        self.replay.config.article_system = {"pending_article_system_setup": {
            "source_scan_run_id": "config:old", "mode": "existing", "route_path": "/stories"}}
        response = SimpleNamespace(status_code=409, data={"error_code": "SETUP_SCAN_CONTEXT_MISSING",
                                                        "retryable": False, "next_action": "scan"})
        with patch.object(views.VibeMarketingArticleSystemSetupView, "post", return_value=response) as post:
            self.replay.advance()
            post.assert_called_once()
            self.assertEqual((self.op.state, self.op.receipt["current_step"]), ("pending", "scan"))
            self.assertEqual(self.op.receipt["source_repins"], 1)
            scan = Mock(return_value={"run_id": "current-scan"})
            with self.replay.source_facts_unchanged():
                self.replay.advance({"scan": scan})
            scan.assert_called_once()
            post.assert_called_once()
        captured = []
        self.replay.advance({"setup": self.replay.setup_handler(captured)},
                            SimpleNamespace(status="completed", result={}, workflow="repo_scan"))
        self.assertEqual(captured[0]["source_scan_run_id"], "current-scan")
        self.assertEqual(captured[0]["article_surface_url"], "/stories")

    def test_worker_scan_failure_must_be_settled_and_still_within_budget(self):
        for pending, count, rescan in ((False, 0, True), (True, 0, False), (False, prepare.SOURCE_REPIN_LIMIT, False)):
            with self.subTest(pending=pending, count=count):
                self.setUp()
                self.op.receipt.update(child_run_id="setup", current_step="setup", source_repins=count)
                child = SimpleNamespace(run_id="setup", status="failed", workflow="article_system_setup",
                    run_request={"dispatch_pending_resolution": pending},
                    result={"error_code": "SETUP_SCAN_CONTEXT_MISSING", "retryable": False})
                with patch.object(prepare, "_queue_superseded_setup_cleanup"):
                    self.replay.advance(child=child)
                self.assertEqual(self.op.receipt.get("current_step") == "scan", rescan)
                self.assertEqual(self.op.receipt["source_repins"], count + int(rescan))

    def test_the_worker_upper_case_code_from_a_setup_child_re_pins_and_queues_its_cleanup(self):
        self.op.receipt = {"child_run_id": "refused-setup", "current_step": "setup", "scan_run_id": "old-scan"}
        child = SimpleNamespace(run_id="refused-setup", status="failed", workflow="article_system_setup",
            error="The repository changed.", result={"error_code": "SOURCE_CHANGED", "retryable": False})
        with patch.object(prepare, "_queue_superseded_setup_cleanup") as cleanup:
            self.replay.advance({"setup": Mock()}, child)
        cleanup.assert_called_once()
        self.assertEqual(self.op.state, "pending")
        self.assertEqual(self.op.receipt["current_step"], "scan")
        self.assertNotIn("scan_run_id", self.op.receipt)

    def test_a_still_running_child_is_never_doubled_by_a_re_pin(self):
        from .website_contract import WebsiteAuthorityError
        self.op.receipt = {"child_run_id": "running-setup", "current_step": "setup", "scan_run_id": "old-scan"}
        running = SimpleNamespace(run_id="running-setup", status="running", workflow="article_system_setup")
        with patch("workflow_runs.models.ContentFactoryRun.objects.filter",
                return_value=SimpleNamespace(first=lambda: running)), \
                patch.object(prepare, "_queue_superseded_setup_cleanup") as cleanup:
            prepare.prepare_failure(self.op, "setup", WebsiteAuthorityError("website_source_changed", "Moved."))
        cleanup.assert_not_called()
        self.assertNotIn("source_repins", self.op.receipt)
        self.assertEqual(self.op.receipt["scan_run_id"], "old-scan")
        self.assertEqual(self.op.state, "pending")
        self.assertIn("source_wait_until", self.op.receipt)
        running.status = "completed"
        with patch("workflow_runs.models.ContentFactoryRun.objects.filter",
                   return_value=SimpleNamespace(first=lambda: running)):
            self.assertTrue(prepare._repin_to_current_source(self.op, now=self.op.next_attempt_at))
        self.assertEqual(self.op.receipt["source_repins"], 1)
        self.assertNotIn("source_wait_until", self.op.receipt)

    def test_re_pins_are_bounded_then_try_again_restarts_from_a_fresh_scan(self):
        for repin in range(1, prepare.SOURCE_REPIN_LIMIT + 1):
            self.op.receipt["scan_run_id"] = "stale-scan"
            self.replay.advance({"setup": self.moved(), "scan": self.moved()})
            self.assertEqual((self.op.state, self.op.receipt["source_repins"]), ("pending", repin))
        self.op.receipt["scan_run_id"] = "stale-scan"
        self.replay.advance({"setup": self.moved(), "scan": self.moved()})
        self.assertEqual(self.op.state, "needs_attention")
        self.assertEqual(self.op.receipt["reason_code"], "website_source_changed")
        self.assertEqual(self.op.receipt["user_action"]["id"], "retry")
        # "Try again" must not replay the stale scan id.
        with patch.object(prepare, "authority_guard", return_value=nullcontext(self.op.connection)), \
                patch.object(prepare.WebsiteConnectionOperation.objects, "get_or_create", return_value=(self.op, False)), \
                patch.object(prepare.WebsiteConnectionOperation.objects, "filter",
                    return_value=FrozenPrepareContextTests.rows(first=None)), \
                patch("workflow_runs.models.ContentFactoryRun.objects.filter", return_value=[]):
            prepare.start_prepare(self.replay.config, expected={}, retry=True)
        self.assertEqual(self.op.state, "pending")
        self.assertTrue(self.op.payload["source_reverify"])
        self.assertEqual(self.op.receipt["current_step"], "scan")
        self.assertNotIn("scan_run_id", self.op.receipt)
        self.assertNotIn("source_repins", self.op.receipt)

    def test_a_goal_owned_preparation_is_left_to_the_goal_runner(self):
        from .website_contract import WebsiteAuthorityError
        self.op.receipt = {"goal": {"goal_id": "g"}, "scan_run_id": "old-scan"}
        prepare.prepare_failure(self.op, "setup", WebsiteAuthorityError("website_source_changed", "Moved."))
        self.assertNotEqual(self.op.receipt.get("failure_class"), "waiting")
        self.assertNotIn("source_repins", self.op.receipt)


class AmbiguousPageChoiceTests(SimpleTestCase):
    """A9 / D3: an ambiguous scan never parks a founder on an ask their journey does not show."""

    def setUp(self):
        self.replay = PrepareJourneyReplayTests()
        self.replay.setUp()
        self.op = self.replay.op
        self.replay.facts["resolution"] = {"existence_state": "ambiguous", "ranked_candidates": {"listing_surface_candidates": [
            {"route": "/stories"}, {"metadata": {"route_path": "/news"}}]}}

    def advance(self, *, new_journey):
        captured = []
        with patch("content_factory.founder_journey_cohort.is_new_journey", return_value=new_journey):
            self.replay.advance({"setup": self.replay.setup_handler(captured)})
        return captured

    def assert_dispatched_with_choice(self, captured):
        self.assertNotEqual(self.op.state, "needs_user")
        self.assertEqual((captured[0]["article_surface_mode"], captured[0]["article_surface_url"]), ("existing", "/stories"))
        self.assertEqual(self.op.receipt["setup_run_id"], "setup-child")
        self.assertEqual(self.op.receipt["article_page_choice"], {"version": 1, "chosen_by": "mlai", "mode": "existing",
            "route": "/stories", "alternatives": ["/news"], "reason": "first_candidate", "changeable": True})

    def test_new_journey_org_gets_a_setup_dispatch_not_a_silent_ask(self):
        """Lilia Daily Planner (org 209): waiting on a page choice the new journey never showed, since 9 Nov."""
        self.assert_dispatched_with_choice(self.advance(new_journey=True))

    def test_legacy_org_with_auto_page_on_gets_a_setup_dispatch(self):
        from django.test import override_settings
        with override_settings(ARTICLES_AUTO_PAGE_ENABLED=True):
            self.assert_dispatched_with_choice(self.advance(new_journey=False))

    def test_legacy_org_with_auto_page_off_keeps_the_ask_its_cards_render(self):
        self.advance(new_journey=False)
        self.assertEqual(self.op.state, "needs_user")
        self.assertEqual(self.op.receipt["user_action"], {"id": "choose_articles_page", "candidates": ["/stories", "/news"]})

    def test_recorded_consent_to_pick_is_never_overridden(self):
        from django.test import override_settings
        journey = self.replay.journey()
        organization = SimpleNamespace(pk=7)
        for auto_page in (False, True):
            for new_journey in (False, True):
                with self.subTest(auto_page=auto_page, new_journey=new_journey), \
                        override_settings(ARTICLES_AUTO_PAGE_ENABLED=auto_page), \
                        patch("content_factory.founder_journey_cohort.is_new_journey", return_value=new_journey), \
                        self.assertRaises(prepare.WebsiteAuthorityError) as raised:
                    prepare._setup_surface(self.replay.config, journey, organization=organization,
                        goal={"consent": {"answers": {"page_policy": "pick"}}})
                self.assertEqual(raised.exception.code, "articles_page_choice_required")
                self.assertEqual(raised.exception.user_action["id"], "choose_articles_page")
                self.assertEqual(sorted(raised.exception.user_action["candidates"]), ["/news", "/stories"])

    def test_a_listing_the_scan_prefers_is_the_one_picked(self):
        self.replay.facts["resolution"]["listing_surface"] = {"route": "/news"}
        choice = {}
        with patch("content_factory.founder_journey_cohort.is_new_journey", return_value=True):
            picked = prepare._setup_surface(self.replay.config, self.replay.journey(),
                organization=SimpleNamespace(pk=7), choice=choice)
        self.assertEqual(picked, ("existing", "/news"))
        self.assertEqual((choice["alternatives"], choice["reason"]), (["/stories"], "preferred_listing"))

    def test_the_new_journey_ask_for_a_page_stays_retired_only_where_a_pick_was_recorded(self):
        """Invariant over RETIRED_ACTIONS: the page-choice emitter only raises it under recorded consent."""
        from .founder_journey import RETIRED_ACTIONS
        self.assertIn("choose_articles_page", RETIRED_ACTIONS)
        organization = SimpleNamespace(pk=7)
        resolutions = ({"existence_state": "ambiguous", "listing_surface_candidates": [{"route": f"/r{index}"} for index in range(count)]}
            for count in range(0, 5))
        for resolution in resolutions:
            self.replay.facts["resolution"] = resolution
            with self.subTest(resolution=resolution), \
                    patch("content_factory.founder_journey_cohort.is_new_journey", return_value=True):
                mode, route = prepare._setup_surface(self.replay.config, self.replay.journey(), organization=organization)
                self.assertIn(mode, {"existing", "none"})
