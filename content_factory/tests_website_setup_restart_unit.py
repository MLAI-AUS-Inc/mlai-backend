"""The owner can restart one stopped setup without replacing website consent."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from . import tests_prepare_journey_unit as replay
from . import website_setup_restart as restart
from . import website_goal, website_goal_evidence
from .website_contract import WebsiteAuthorityError
from .website_operations import prepare_receipt


@override_settings(ARTICLES_PREPARE_SETUP_DISPATCH_LIMIT=3, ARTICLES_PREPARE_STICKY_STOP_ENABLED=True,
                   ARTICLES_SETUP_DOCTOR_REPAIRS_ENABLED=False, ARTICLES_SETUP_CONSENT_ENABLED=False)
class OwnerRestartTests(SimpleTestCase):
    def setUp(self):
        self.replay = replay.PrepareJourneyReplayTests()
        self.replay.setUp()
        self.op, self.config, self.user = self.replay.op, self.replay.config, self.replay.user
        self.site = self.op.connection
        self.site.pk = self.op.connection_id = self.config.website_connection_id = uuid4()
        self.site.authorized_by_id = self.user.pk
        self.site.organization.pk = self.site.organization_id
        self.user.is_active = True
        self.site.capabilities = {}
        self.site.blockers = []
        self.site.repository_mutations = Mock()
        self.site.repository_mutations.filter.return_value.exclude.return_value.exists.return_value = False
        self.site.operations = Mock()
        self.site.operations.filter.return_value.exists.return_value = False
        self.site.operations.select_for_update.return_value.get.return_value = self.op
        self.op.state = "stopped"
        self.op.payload.update(attempt=3, retry_epoch="old", run_id="failed", repair_setup=True)
        self.op.receipt = {
            "status": "stopped", "reason_code": "setup_attempt_cap_reached", "failure_class": "unsupported",
            "retryable": False, "current_step": "setup", "channel_options": ["portable"],
            "user_action": {"id": "choose_article_channel"}, "child_run_id": "failed",
            "setup_run_id": "failed", "scan_run_id": "old-scan", "setup_dispatch_run_ids": ["first", "failed"],
            "stop_streak": {"code": "setup_attempt_cap_reached", "count": 1}, "tries": 3, "failures_total": 4,
        }
        self.config.pk = 10
        self.config.save = Mock()
        self.config.article_system = {"other": "preserved", "article_setup_reset": {"excludedRunIds": ["past"]},
            "pending_article_system_setup": {"setup_run_id": "failed", "source_scan_run_id": "old-scan",
                                               "mode": "none", "route_path": "/stale"}}
        self.expected = {"website_connection_id": str(self.site.pk), "connection_generation": 3,
                         "configuration_revision": 2, "repository_id": "123"}
        self.submitted = {"operation_id": str(self.op.pk), "operation_attempt": 3, "setup_run_id": "failed"}
        self.run = SimpleNamespace(run_id="failed", status="failed", approval_state="not_required",
                                   workflow="article_system_setup", result={}, pr_url=None)
        self.rows = Mock()
        self.rows.filter.return_value.order_by.return_value.first.return_value = self.run
        self.rows.select_for_update.return_value = self.rows
        self.rows.exclude.return_value.exists.return_value = False
        self.enterContext(patch.object(restart.ContentFactoryRun.objects, "filter", return_value=self.rows))
        configs = self.enterContext(patch.object(restart.OrganizationContentConfig.objects, "select_for_update"))
        configs.return_value.filter.return_value.first.return_value = self.config
        self.allowed = self.enterContext(patch.object(restart, "user_may_use_organization", return_value=True))
        self.enterContext(patch.object(restart, "observed_source_sha", return_value="a" * 40))
        self.open_pr = self.enterContext(patch.object(restart, "open_setup_pr_run", return_value=None))
        self.enterContext(patch("content_factory.website_journey.current_operation", return_value=self.op))
        self.enterContext(patch("content_factory.website_run_authority.owned_goal_child", return_value=None))
        self.enterContext(patch("content_factory.failure_policy_engine.pull_request_cap_reached", return_value=False))
        self.enterContext(patch("content_factory.website_prepare_sticky_stop.daily_scans", return_value=0))
        self.enterContext(patch("content_factory.website_setup_owner_approval.require_owner_click"))
        self.enterContext(patch("content_factory.website_prepare._adopt_source_checks"))
        self.enterContext(patch.object(restart, "authority_guard", side_effect=lambda *a, **kw: nullcontext(self.site)))

    def offer(self):
        return restart.offer(self.op, self.config, company_id=9, user=self.user)

    def submit(self, **overrides):
        return restart.restart(self.config, company_id=9, user=self.user, expected=self.expected,
                               submitted={**self.submitted, **overrides})

    @override_settings(ARTICLES_SETUP_DOCTOR_REPAIRS_ENABLED=True)
    def test_overdue_automatic_repair_only_releases_a_settled_child_to_the_owner(self):
        from datetime import timedelta
        self.op.state = "needs_attention"
        self.op.receipt.update(reason_code="SEED_DETAIL_ROUTE_NOT_RENDERED", failure_class="repairable",
                               status="needs_attention", user_action=None)
        self.op.updated_at = timezone.now()
        self.assertFalse(self.offer())
        self.assertIn("example article", prepare_receipt(self.op)["message"])
        self.op.updated_at -= timedelta(hours=1)
        self.run.status = "running"
        self.assertFalse(self.offer())
        self.run.status = "failed"
        self.assertEqual(self.offer()["restart_setup"], self.submitted)
        self.op.receipt["setup_dispatch_cap"] = {"limit": 3}
        self.assertFalse(self.offer())

    def test_partial_retry_binding_never_falls_through_to_a_legacy_prepare(self):
        from . import website_prepare
        self.site.configuration_version = 2
        with patch.object(website_prepare, "authority_guard", return_value=nullcontext(self.site)), \
                patch("content_factory.website_lifecycle.guard_removal"):
            for partial in ({"operation_id": str(self.op.pk), "retry": True},
                            {"operation_attempt": 3, "retry": True},
                            {"operation_attempt": 3, "operation_id": str(self.op.pk)}):
                with self.subTest(partial=partial), self.assertRaises(WebsiteAuthorityError) as failure:
                    website_prepare.start_prepare(self.config, expected={**self.expected, **partial},
                        company_id=self.op.payload["company_id"], user=self.user, retry=True)
                self.assertEqual(failure.exception.code, "website_operation_changed")

    def test_manual_retry_is_fenced_to_the_owner_attempt_and_revision(self):
        self.site.configuration_version = 2
        self.op.receipt = {"reason_code": "SEED_DETAIL_ROUTE_NOT_RENDERED"}
        expected = {**self.expected, "retry": True, "operation_id": str(self.op.pk), "operation_attempt": 3}

        def check(**changes):
            restart.guard_owner_retry(self.site, {**expected, **changes}, company_id=self.op.payload["company_id"], user=self.user)

        check()
        for changes in ({"operation_id": "moved"}, {"operation_attempt": 2}, {"configuration_revision": 1},
                        {"operation_attempt": True}, {"setup_consent": {}}, {"article_preview": {}}, {"retry": False}):
            with self.subTest(changes=changes), self.assertRaises(WebsiteAuthorityError):
                check(**changes)
        for change in ({"setup_dispatch_cap": {"limit": 3}}, {"first_article_billing": {"pending": True}},
                       {"remote_outcome_unknown": True}, {"hold_owner": "staff"}):
            with patch.dict(self.op.receipt, change), self.assertRaises(WebsiteAuthorityError):
                check()
        with patch.dict(self.op.payload, {"article_preview": {"route": "/news"}}), self.assertRaises(WebsiteAuthorityError):
            check()
        with patch.dict(self.op.receipt, {"goal": {"target": "ready"}}), self.assertRaises(WebsiteAuthorityError):
            check()
        self.site.authorized_by_id = -1
        with self.assertRaises(WebsiteAuthorityError):
            check()

    def test_worker_cap_starts_once_with_new_scan_then_uses_its_id(self):
        self.assertEqual(self.offer(), {"restart_setup": self.submitted})
        self.submit()
        self.assertEqual(self.offer(), {})
        self.assertEqual(self.op.state, "pending")
        self.assertTrue(prepare_receipt(self.op)["restarted_setup"])
        with patch.dict(self.op.payload, attempt=5):
            self.assertNotIn("restarted_setup", prepare_receipt(self.op))
        self.assertEqual(self.op.receipt["current_step"], "scan")
        self.assertEqual(self.op.receipt["setup_dispatch_run_ids"], ["first", "failed"])
        self.assertEqual(self.op.receipt["failures_total"], 4)
        for key in ("scan_run_id", "setup_run_id", "channel_options", "failure_class"):
            self.assertNotIn(key, self.op.receipt)
        self.assertNotIn("run_id", self.op.payload)
        self.assertEqual(self.op.payload["attempt"], 4)
        epoch = self.op.payload["retry_epoch"]
        self.assertNotEqual(epoch, "old")
        self.assertEqual(self.config.article_system,
                         {"other": "preserved", "article_setup_reset": {"excludedRunIds": ["failed", "past"]}})
        self.assertEqual(self.site.generation, 3)
        self.assertEqual(self.site.state, "connected")
        self.submit()
        self.op.save.assert_called_once()
        self.config.save.assert_called_once()
        self.assertEqual(epoch, self.op.payload["retry_epoch"])
        captured = []
        scan = Mock(return_value={"run_id": "fresh"})
        handlers = {"scan": scan, "setup": self.replay.setup_handler(captured)}
        with self.replay.source_facts_unchanged():
            self.replay.advance(handlers)
        self.assertEqual(self.op.receipt["scan_run_id"], "fresh")
        self.assertFalse(captured)
        self.replay.advance(handlers, child=SimpleNamespace(status="completed", workflow="repo_scan", result={}))
        scan.assert_called_once()
        self.assertEqual(captured[0]["source_scan_run_id"], "fresh")
        self.assertEqual(captured[0]["retry_epoch"], epoch)
        self.assertEqual(self.op.receipt["setup_dispatch_run_ids"], ["first", "failed", "setup-child"])

    def test_scan_failure_before_first_setup_has_no_run_to_discard(self):
        self.config.article_system.pop("pending_article_system_setup")
        self.rows.filter.return_value.order_by.return_value.first.return_value = None
        # A missing child cannot be assumed to have failed.
        self.assertFalse(self.offer())
        self.op.receipt.pop("setup_run_id")
        self.op.receipt.update(current_step="scan", child_run_id="old-scan", reason_code="scan_failed")
        self.submitted.pop("setup_run_id")
        self.assertEqual(self.offer(), {"restart_setup": self.submitted})
        self.submit()
        self.config.save.assert_not_called()
        self.assertIsNone(self.op.receipt["child_run_id"])
        self.assertTrue(self.op.payload["source_reverify"])
        self.assertNotIn("scan_run_id", self.op.receipt)

    def test_prepare_endpoint_restarts_once_and_rejects_stale_submissions(self):
        from .website_views import WebsiteConnectionActionView

        request = SimpleNamespace(user=self.user, headers={}, data={**self.expected, "company_id": "9",
            "restart_setup": self.submitted})
        self.config.refresh_from_db = Mock()
        self.op.updated_at = timezone.now()
        self.enterContext(patch("content_factory.website_views._context",
                                return_value=(self.replay.context, self.config, None)))
        self.enterContext(patch("content_factory.website_goal_audit.observe_owner_http"))
        self.enterContext(patch("content_factory.website_views.summary_for", return_value={}))
        self.enterContext(patch("content_factory.website_journey.journey_for_context", return_value={}))
        self.enterContext(patch("content_factory.website_readiness.founder_payload", return_value={}))
        self.enterContext(patch("content_factory.website_status.add_status", side_effect=lambda data, *a, **kw: data))
        start = self.enterContext(patch("content_factory.website_prepare.start_prepare"))
        view = WebsiteConnectionActionView()
        for _ in range(2):
            response = view.post(request, "prepare")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data["operation"]["receipt"]["restarted_setup"])
            self.assertEqual(response.data["operation"]["attempt"], 4)
        request.data["restart_setup"] = {**self.submitted, "setup_run_id": "stale"}
        self.assertEqual(view.post(request, "prepare").status_code, 409)
        self.op.save.assert_called_once()
        start.assert_not_called()

    def test_unresolved_update_never_replaces_newer_review(self):
        self.run.status = self.run.approval_state = "approval_required"
        self.run.run_id = "ready"
        self.config.article_system["pending_article_system_setup"]["setup_run_id"] = "ready"
        self.site.operations.filter.return_value.exists.return_value = True
        with patch.object(restart.website_setup_preview, "recoverable", return_value=True), \
             patch.object(restart.website_setup_preview, "founder_preview", return_value={"approval_eligible": True}) as preview:
            self.assertEqual(self.offer(), {"review_setup_run_id": "ready"})
            with self.assertRaises(WebsiteAuthorityError):
                self.submit()
            preview.return_value = {"approval_eligible": False}
            self.assertEqual(self.offer(), {})
        self.op.save.assert_not_called()

    def test_owner_company_generation_and_exact_attempt_are_required(self):
        for changes in ({"setup_run_id": "stale"}, {"operation_attempt": 2}, {"operation_attempt": True}, {"operation_id": "stale"}, {"extra": 1}):
            with self.assertRaises(WebsiteAuthorityError):
                self.submit(**changes)
        for obj, key, wrong in ((self.site, "state", "paused"), (self.op, "state", "running"),
                                (self.op, "generation", 2), (self.user, "pk", 5), (self.user, "is_active", False)):
            with patch.object(obj, key, wrong):
                self.assertFalse(self.offer())
                with self.assertRaises(WebsiteAuthorityError):
                    self.submit()
        for field, wrong in (("configuration_revision", 1), ("repository_id", 222), ("setup_consent", {})):
            with patch.dict(self.expected, {field: wrong}), self.assertRaises(WebsiteAuthorityError):
                self.submit()
        with patch.dict(self.op.payload, company_id="wrong"), self.assertRaises(WebsiteAuthorityError):
            self.submit()
        self.allowed.return_value = False
        with self.assertRaises(WebsiteAuthorityError):
            self.submit()
        self.op.save.assert_not_called()
        self.config.save.assert_not_called()

    def test_no_duplicates_or_bypassing_limits_and_owner_consent(self):
        for fields in ({"setup_dispatch_run_ids": ["a", "b", "c"]}, {"scan_dispatches": 6},
                       {"status": "staff_fixing"}, {"status": "cant_be_done_yet"},
                       {"remote_outcome_unknown": True}, {"first_article_billing": {"state": "reserved"}},
                       {"goal": {"target": "first_article_live"}}, {"user_action": {"id": "merge_pr"}},
                       {"stop_streak": {"code": "setup_attempt_cap_reached", "count": 3}}):
            with self.subTest(fields=fields), patch.dict(self.op.receipt, fields):
                self.assertFalse(self.offer())
                with self.assertRaises(WebsiteAuthorityError):
                    self.submit()
        for status in ("completed", "approval_required", "running"):
            with patch.object(self.run, "status", status):
                self.assertFalse(self.offer())
        with patch.object(self.run, "pr_url", "https://github.com/fixture/site/pull/1"):
            self.assertFalse(self.offer())
        self.site.operations.filter.return_value.exists.return_value = True
        self.assertFalse(self.offer())
        self.op.save.assert_not_called()

    def test_direct_setup_race_and_mutation_only_pr(self):
        self.config.article_system.pop("pending_article_system_setup")
        with patch.object(self.run, "run_id", "just-failed"), self.assertRaises(WebsiteAuthorityError):
            self.submit()
        self.site.repository_mutations.filter.return_value.exclude.return_value.exists.return_value = True
        self.assertFalse(self.offer())
        with self.assertRaises(WebsiteAuthorityError):
            self.submit()
        self.op.save.assert_not_called()

    def test_in_flight_dispatch_or_earlier_open_pull_request_prevents_reset(self):
        with patch.dict(self.config.article_system, {"pending_article_system_setup": {"status": "pending_generation"}}):
            self.assertFalse(self.offer())
        with patch.object(self.run, "run_request", {"dispatch_pending_resolution": True}, create=True):
            self.assertFalse(self.offer())
        self.open_pr.return_value = SimpleNamespace(run_id="earlier-setup")
        self.assertFalse(self.offer())
        with self.assertRaises(WebsiteAuthorityError):
            self.submit()
        self.op.save.assert_not_called()
        self.config.save.assert_not_called()

    def test_ready_goal_keeps_its_usage_and_needs_fresh_inventory(self):
        goal = website_goal.new_goal("goal", website_goal.scope_for(self.site, 9), target="ready", now=timezone.now())
        self.op.receipt.update(goal=goal)
        with patch.object(website_goal, "enrolled", return_value=True), \
                patch.object(restart.website_goal_budget, "enabled", return_value=False):
            self.submit()
        self.assertEqual(self.op.receipt["goal"]["child_run_history"], ["failed", "old-scan"])
        self.assertEqual(self.op.receipt["goal"]["goal_id"], goal["goal_id"])
        self.site.scan_snapshots = Mock()
        journey = self.replay.journey()
        journey["repository"] = {"sourceSha": "a" * 40}
        proofs, source = website_goal_evidence.collect_proofs(self.op, self.replay.context, self.config, journey,
                                                             now=timezone.now())
        self.assertEqual(source, "a" * 40)
        self.assertNotIn("understood", proofs)
        self.site.scan_snapshots.filter.assert_not_called()
        self.op.receipt["scan_run_id"] = "fresh"
        self.config.default_publish_target_id = None
        self.site.scan_snapshots.filter.return_value.exclude.return_value.order_by.return_value.first.return_value = None
        proofs, _ = website_goal_evidence.collect_proofs(self.op, self.replay.context, self.config, journey,
                                                        now=timezone.now())
        self.site.scan_snapshots.filter.assert_called_once_with(generation=3, source_sha=source, run_id="fresh")
        self.assertNotIn("understood", proofs)
