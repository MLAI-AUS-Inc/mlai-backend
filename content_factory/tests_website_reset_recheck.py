"""Reset, re-entry, stale review and removal fence regressions with synthetic data."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from workflow_runs.models import ContentFactoryRun

from . import website_lifecycle as lifecycle
from . import website_reset as reset
from .models import WrittenArticle
from .tests_website_connection_lifecycle import LifecycleSite
from .website_connections import contract_for, transition_connection
from .website_contract import WebsiteAuthorityError, validate_authority
from .website_journey import current_operation
from .website_models import WebsiteConnectionOperation
from .website_operations import operation_summary
from .website_status import status_for_context


@override_settings(ARTICLES_WEBSITE_STATUS_V1_ENABLED=True, ARTICLES_WEBSITE_REMOVAL_ENABLED=True)
class WebsiteResetTests(LifecycleSite, TestCase):
    def setUp(self):
        super().setUp()
        self.run.delete()
        self.context = SimpleNamespace(organization=self.built.organization, company=self.built.company,
            profile=SimpleNamespace(user=self.owner))
        self.config.daily_discovery_enabled = True
        self.config.save(update_fields=["daily_discovery_enabled"])
        self.post = WrittenArticle.objects.create(organization=self.built.organization,
            slug="kept", title="Keep me", publish_status="live", content_path="blog/kept.md")
        self.draft = WrittenArticle.objects.create(organization=self.built.organization,
            slug="draft", title="Draft", publish_status="written")
        self.scope = {**contract_for(self.connection), "configuration_revision": self.connection.configuration_version,
            "recheck": True}
        verified = patch.object(reset, "verify_repository_access", return_value=self.metadata())
        verified.start()
        self.addCleanup(verified.stop)

    def start(self, **data):
        return reset.request_reset(self.config, user=self.owner, context=self.context, data={**self.scope, **data},
            key="reset-test")

    def reviewed(self):
        token = self.start(review_only=True)["token"]
        return self.start(reset_review=token, confirmed=True), token

    def test_owner_review_and_replay_keep_drafts_placements_and_writes_off(self):
        journey = {}
        lifecycle.project_owner(journey, self.context, self.config)
        self.assertEqual(journey["lifecycleVersion"], 1)
        review = journey["resetReview"]
        self.assertEqual((review["publishedCount"], review["draftCount"], review["scheduled"]), (1, 1, True))
        op = self.start(reset_review=review["token"], confirmed=True)
        self.config.refresh_from_db()
        self.assertEqual(self.start(reset_review=review["token"], confirmed=True).pk, op.pk)
        self.assertEqual(op.generation, self.connection.generation + 1)
        self.assertTrue(op.payload["held_schedule"]["daily_discovery_enabled"])
        self.assertFalse(self.config.daily_discovery_enabled)
        self.assertFalse(self.config.default_publish_target_id)
        self.assertEqual(WrittenArticle.objects.filter(pk__in=[self.draft.pk, self.post.pk]).count(), 2)
        self.assertEqual(op.receipt["recheck"], True)
        self.assertEqual(op.payload["source"]["route"], "/blog")
        with self.assertRaises(WebsiteAuthorityError):
            self.start(reset_review=review["token"] + "x", confirmed=True)

    def test_reject_changed_article_at_same_count_and_unconfirmed_or_expired_review(self):
        token = self.start(review_only=True)["token"]
        for args in ({}, {"confirmed": "true"}, {"confirmed": True, "reset_review": "edited"}):
            with self.assertRaises(WebsiteAuthorityError):
                self.start(**{"reset_review": token, **args})
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp()+1800):
            with self.assertRaises(WebsiteAuthorityError):
                self.start(reset_review=token, confirmed=True)
        self.post.content_path = "changed/path.md"
        self.post.save()
        with self.assertRaises(WebsiteAuthorityError):
            self.start(reset_review=token, confirmed=True)
        self.assertFalse(self.connection.operations.filter(action="reset").exists())

    def test_lost_grant_and_owner_cannot_reset_or_retry(self):
        token = self.start(review_only=True)["token"]
        with patch.object(reset, "verify_repository_access", return_value=self.metadata(installation_id="different")):
            with self.assertRaises(WebsiteAuthorityError):
                self.start(reset_review=token, confirmed=True)
        self.config.website_connection.authorized_by = None
        with self.assertRaises(WebsiteAuthorityError):
            self.start(reset_review=token, confirmed=True)
        self.assertFalse(self.connection.operations.filter(action="reset").exists())

    def test_receipt_and_goal_always_agree_on_pending_reset(self):
        op, _ = self.reviewed()
        self.config.refresh_from_db()
        site = self.config.website_connection
        site.operations.create(action="prepare", state="completed", payload={"company_id": str(self.built.company.pk)},
            generation=site.generation, idempotency_key="stale", receipt={})
        current = current_operation(site, company_id=self.built.company.pk)
        self.assertEqual(current, op)
        journey = {"operation": operation_summary(current), "actions": [{"id": "prepare"}],
            "allowedActions": ["prepare", "disconnect"], "nextAction": {"id":"prepare"}}
        lifecycle.project_owner(journey, self.context, self.config)
        status = status_for_context(self.context, self.config, journey=journey)
        self.assertEqual((status["state"], status["title"], status["operationId"]), ("working", "Reset requested", str(op.pk)))
        self.assertIsNone(status["action"])
        self.assertIsNone(journey["nextAction"])
        self.assertNotIn("prepare", journey["allowedActions"])
        self.assertNotIn("resetReview", journey)

    def test_legacy_clear_never_dispatches_prepare(self):
        op = transition_connection(self.config, action="reset", expected=self.scope, idempotency_key="legacy")
        op.state = "completed"
        op.save()
        self.config.refresh_from_db()
        status = status_for_context(self.context, self.config, journey={"operation": operation_summary(op)})
        self.assertEqual(status["title"], "Saved setup cleared")
        self.assertEqual(status["action"]["id"], "prepare")
        with patch.object(reset, "_check") as check:
            reset.advance(op.pk)
            check.assert_not_called()

    def test_in_progress_removal_prevents_concurrent_writes_and_reset(self):
        op = self.connection.operations.create(action="remove-articles", state="awaiting_merge", payload={},
            generation=self.connection.generation, idempotency_key="removing", receipt={})
        self.assertEqual(current_operation(self.connection, company_id=self.built.company.pk), op)
        for action in ("publish", "setup", "merge", "config_write", "preview"):
            with self.assertRaises(WebsiteAuthorityError):
                validate_authority(self.connection, self.scope, action=action)
        with self.assertRaises(WebsiteAuthorityError):
            transition_connection(self.config, action="reset", expected=self.scope)
        self.assertEqual(transition_connection(self.config, action="disconnect", expected=self.scope).action, "disconnect")

    def test_valid_scan_reuses_only_a_unique_existing_route(self):
        op, _ = self.reviewed()
        op.state = "rechecking"
        op.next_attempt_at = timezone.now()-timedelta(seconds=1)
        op.save()
        with patch("content_factory.website_prepare._dispatch_prepare_step", return_value={"run_id": "scan-1"}) as scan:
            reset.advance(op.pk)
            reset.advance(op.pk)
            scan.assert_called_once()
        op.refresh_from_db()
        self.assertEqual(op.receipt["scan_run_id"], "scan-1")
        site = op.connection
        run = ContentFactoryRun.objects.create(organization=self.built.organization, domain=self.built.organization.domain,
            run_id="scan-1", workflow="repo_scan", status="completed", run_request=contract_for(site), github_repo=site.github_repo)
        site.scan_snapshots.create(generation=site.generation, run_id=run.run_id, source_sha="f" * 40,
            fingerprint="synthetic", detector_version="v1", evidence={"scan_complete": True})
        inventory = {"complete": True, "sourceSha":"f"*40, "resolution":{"existence_state":"confirmed",
            "listing_surface":{"route":"/blog"}}}
        with patch("content_factory.website_discovery.current_inventory", return_value=inventory), \
                patch("content_factory.website_setup_owner_approval.requires_owner_click", return_value=True):
            inventory["resolution"]["listing_surface"]["route"] = "/journal"
            self.assertEqual(reset._check(op)[0], "review_required")
            inventory["resolution"]["listing_surface"]["route"] = "/blog"
            op.next_attempt_at = timezone.now()-timedelta(seconds=1)
            op.save()
            reset.advance(op.pk)
        op.refresh_from_db()
        self.assertEqual(op.state, "completed", op.receipt)
        child = WebsiteConnectionOperation.objects.get(pk=op.receipt["prepare_id"])
        self.assertEqual(child.payload["article_preview"]["route"], "/blog")
        self.assertEqual(child.generation, op.generation)
        self.assertEqual(child.receipt["scan_run_id"], run.run_id)

    def test_action_endpoint_crosses_revision_only_for_replay_of_the_same_review(self):
        from rest_framework.test import APIRequestFactory, force_authenticate
        from .website_views import WebsiteConnectionActionView
        company_id = str(self.built.company.pk)
        def post(**changes):
            request = APIRequestFactory().post(f"/website-connection/reset?company_id={company_id}",
                {"company_id": company_id, **self.scope, **changes}, format="json")
            force_authenticate(request, user=self.built.owner)
            return WebsiteConnectionActionView.as_view()(request, action="reset")
        with patch("content_factory.vibe_marketing_views._article_capabilities_for_context", return_value={}):
            review = post(review_only=True)
            self.assertEqual(review.status_code, 200, review.data)
            self.assertFalse(self.connection.operations.filter(action="reset").exists())
            body = {"confirmed": True, "reset_review": review.data["resetReview"]["token"]}
            first, repeated = post(**body), post(**body)
            self.assertEqual(first.status_code, 200, first.data)
            self.assertEqual(repeated.status_code, 200, repeated.data)
            self.assertEqual(first.data["operation"]["id"], repeated.data["operation"]["id"])
            self.assertEqual(first.data["websiteStatus"]["state"], "working")
            self.assertEqual(first.data["websiteJourney"]["resetBlocker"], "busy")
            self.assertEqual(first.data["websiteJourney"]["operation"]["action"], "reset")
            self.assertIsNone(first.data["websiteJourney"]["nextAction"])
            self.assertEqual(post(confirmed=True, reset_review="different").status_code, 409)

    def test_changed_website_requires_positive_selection_and_waits_for_old_work(self):
        from .website_connections import PreparedWebsiteBinding
        from .website_removal_manifest import archived_run, capabilities, current_articles
        self.post.source_run_id = "old-source"
        self.post.save(update_fields=["source_run_id"])
        prepared = PreparedWebsiteBinding(metadata=self.metadata(repository_id=999, github_repo="banksia/new"),
            app_root="", branch="main", site_url=self.built.organization.domain)
        dst = {"githubRepo": "banksia/new", "branch": "main"}
        with patch.object(reset, "prepare_website_binding", return_value=prepared), \
                patch("content_factory.website_source_sync.read_head", return_value="f" * 40) as read_head:
            offer = self.start(review_only=True, destination=dst)
            self.assertEqual(offer["destination"]["repositoryId"], "999")
            self.assertEqual(self.config.website_connection_id, self.connection.pk)
            with self.assertRaises(WebsiteAuthorityError):
                self.start(confirmed=True, reset_review=offer["token"])
            read_head.return_value = "a" * 40
            with self.assertRaises(WebsiteAuthorityError):
                self.start(confirmed=True, reset_review=offer["token"], destination=dst)
            read_head.return_value = "f" * 40
            op = self.start(confirmed=True, reset_review=offer["token"], destination=dst)
            self.assertEqual(self.start(confirmed=True, reset_review=offer["token"], destination=dst).pk, op.pk)
        self.assertNotEqual(op.connection_id, self.connection.pk)
        self.assertEqual(op.connection.repository_id, 999)
        self.assertEqual(op.payload["source"]["repository_id"], 777)
        self.assertTrue(self.connection.targets.filter(generation=self.connection.generation).exists())
        self.assertTrue(self.connection.operations.filter(action="disconnect", pk=op.payload["wait_for"]).exists())
        self.assertEqual(reset._check(op)[1]["status"], "waiting_for_previous_site")
        self.post.refresh_from_db()
        self.assertEqual(self.post.content_path, "blog/kept.md")
        self.config.refresh_from_db()
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.state, "disconnected")
        with self.assertRaises(WebsiteAuthorityError):
            validate_authority(self.connection, self.scope, action="publish")
        with self.assertRaises(WebsiteAuthorityError):
            validate_authority(op.connection, contract_for(op.connection), action="publish")
        self.assertFalse(op.connection.targets.exists())
        self.assertFalse(self.config.auto_publish or self.config.daily_discovery_enabled)
        retained = reset.retained_placements(self.config.organization_id)
        self.assertEqual(set(retained), {str(self.post.pk)})
        self.assertEqual(retained[str(self.post.pk)]["connectionId"], str(self.connection.pk))
        self.assertTrue(archived_run(self.config.organization_id, "old-source"))
        self.assertEqual(list(current_articles(self.config.organization).values_list("pk", flat=True)), [self.draft.pk])
        summary = capabilities(self.config)
        self.assertEqual((summary["previousPublishedCount"], summary["publishedCount"]), (1, 0))
        self.assertEqual(summary["previousSite"]["githubRepo"], self.connection.github_repo)
        self.assertNotIn("installationId", summary["previousSite"])

    def test_reconcile_then_dispatch_once_and_stop_if_owner_withdraws(self):
        from .website_reconciliation import process_website_connection_operations
        op, _ = self.reviewed()
        with patch("content_factory.website_prepare._dispatch_prepare_step", return_value={"run_id": "current"}) as scan:
            process_website_connection_operations(connection_id=op.connection_id)
            op.refresh_from_db()
            self.assertEqual(op.state, "rechecking", op.receipt)
            process_website_connection_operations(connection_id=op.connection_id)
            op.refresh_from_db()
            self.assertEqual(op.receipt["scan_run_id"], "current")
            scan.assert_called_once()
            self.config.refresh_from_db()
            transition_connection(self.config, action="disconnect", expected=contract_for(self.config.website_connection))
            reset.advance(op.pk)
            scan.assert_called_once()
            op.refresh_from_db()
            self.assertEqual(op.state, "cancelled")

    def test_bulk_completion_does_not_say_articles_stay_live(self):
        result = lifecycle.project_operation(self.context, self.connection, {
            "id":"test", "action":"disconnect", "state":"completed", "receipt":{"removal_id":"reviewed"}})
        self.assertIn("Removal verified", result["message"])
        self.assertNotIn("stay", result["message"])

    def _scheduled_review(self):
        from .models import NotificationChannel, ResearchAutomation
        channel = NotificationChannel.objects.create(organization=self.built.organization, user=self.owner,
            channel_type="email", route_id="synthetic@example.invalid", consent_state="active")
        job = ResearchAutomation.objects.create(organization=self.built.organization, user=self.owner,
            notification_channel=channel, local_send_times=["09:00"])
        self.config.auto_publish = True
        self.config.save(update_fields=["auto_publish"])
        op, _ = self.reviewed()
        op.state = "completed"
        op.save(update_fields=["state"])
        job.refresh_from_db()
        self.assertEqual(job.status, "paused")
        self.config.refresh_from_db()
        site = self.config.website_connection
        site.verified_sha = "b" * 40
        site.save(update_fields=["verified_sha"])
        site.targets.create(target_key="articles", source_sha=site.verified_sha, generation=site.generation,
            contract={"route_path": "/blog"})
        self.config.default_publish_target_id = "articles"
        self.config.save(update_fields=["default_publish_target_id"])
        journey = {"capabilities": {"canPublishArticle": True}}
        lifecycle.project_owner(journey, self.context, self.config)
        self.assertFalse(journey["heldSchedule"]["canRestore"])
        with patch("content_factory.website_reset_schedule.live_deployment_verified", return_value=True):
            lifecycle.project_owner(journey, self.context, self.config)
        held = journey["heldSchedule"]
        self.assertTrue(held["canRestore"] and held["dailyDiscovery"] and held["autoPublish"])
        self.assertEqual(held["researchSchedules"], 1)
        self.scope = {**contract_for(site), "configuration_revision": site.configuration_version, "recheck": True}
        return job, {"restore_schedule": held["resetId"], "reset_review": held["token"], "confirmed": True}

    def _restore(self, data):
        with patch("content_factory.website_reset_schedule.live_deployment_verified", return_value=True), \
                patch("content_factory.website_journey.journey_for_context",
                    return_value={"capabilities": {"canPublishArticle": True}}), \
                patch("content_factory.website_source_sync.read_head", return_value="b" * 40):
            return self.start(**data)

    def test_restore_only_after_live_verification_and_explicit_new_opt_in_without_backfill(self):
        job, data = self._scheduled_review()
        before = timezone.now()
        with self.assertRaises(WebsiteAuthorityError):
            self._restore({**data, "confirmed": False})
        op = self._restore(data)
        self.assertEqual(self._restore(data).pk, op.pk)
        job.refresh_from_db()
        self.config.refresh_from_db()
        self.assertTrue(self.config.auto_publish and self.config.daily_discovery_enabled)
        self.assertEqual(job.status, "active")
        self.assertGreaterEqual(job.last_scheduled_for_at, before)
        journey = {}
        lifecycle.project_owner(journey, self.context, self.config)
        self.assertNotIn("heldSchedule", journey)

    def test_review_cannot_resume_after_later_channel_opt_out(self):
        job, data = self._scheduled_review()
        channel = job.notification_channel
        channel.delivery_enabled = False
        channel.save(update_fields=["delivery_enabled"])
        with self.assertRaises(WebsiteAuthorityError):
            self._restore(data)
        job.refresh_from_db()
        self.config.refresh_from_db()
        self.assertEqual(job.status, "paused")
        self.assertFalse(self.config.auto_publish or self.config.daily_discovery_enabled)

    def test_reset_review_ignores_previous_generations_and_replaces_only_scans(self):
        site = self.connection
        ContentFactoryRun.objects.create(run_id="stale", workflow="confirmed_topic",
            domain=self.built.organization.domain, organization=self.built.organization,
            github_repo=site.github_repo, run_request={**contract_for(site), "connection_generation": 0}, status="running")
        ContentFactoryRun.objects.create(run_id="scan", workflow="repo_scan",
            domain=self.built.organization.domain, organization=self.built.organization,
            github_repo=site.github_repo, run_request=contract_for(site), status="running")
        self.assertEqual(self.start(review_only=True)["activeCount"], 0)
        ContentFactoryRun.objects.create(run_id="current", workflow="confirmed_topic",
            domain=self.built.organization.domain, organization=self.built.organization,
            github_repo=site.github_repo, run_request=contract_for(site), status="running")
        review = self.start(review_only=True)
        self.assertEqual(review["activeCount"], 1)
        with self.assertRaises(WebsiteAuthorityError):
            self.start(reset_review=review["token"], confirmed=True)

    def test_worker_respects_exhausted_removal_lease(self):
        self.connection.operations.create(action="remove-articles", state="applying", payload={},
            generation=self.connection.generation, idempotency_key="exhausted", next_attempt_at=None)
        with patch("content_factory.website_removal.recheck") as recheck:
            lifecycle.advance_changes(now=timezone.now(), limit=10, connection_id=self.connection.pk)
        recheck.assert_not_called()

    def test_reset_selection_resumes_the_normal_page_chooser_without_an_old_goal(self):
        from .website_status import add_status
        op, _ = self.reviewed()
        op.state = "review_required"
        op.receipt["status"] = "choose_page"
        op.save()
        self.config.refresh_from_db()
        journey = {"operation": operation_summary(op)}
        with patch("content_factory.website_setup_consent.setup_plan", return_value={"version": 1}):
            status = add_status({}, self.context, self.config, journey=journey)["websiteStatus"]
        self.assertEqual(status["action"]["id"], "prepare")
        self.assertIsNone(status["operationId"])
        self.assertIsNone(status["goalId"])
        self.assertEqual(status["setupPlan"]["version"], 1)

    def test_blocked_jobs_are_terminal_but_an_open_proposal_still_blocks_reset(self):
        site = self.connection
        blocked = ContentFactoryRun.objects.create(run_id="already-stopped", workflow="confirmed_topic",
            domain=self.built.organization.domain, organization=self.built.organization,
            github_repo=site.github_repo, run_request=contract_for(site), status="blocked")
        self.assertEqual(self.start(review_only=True)["activeCount"], 0)
        self.draft.publish_status = "pr_open"
        self.draft.save(update_fields=["publish_status"])
        review = self.start(review_only=True)
        self.assertEqual(review["activeCount"], 1)
        with self.assertRaises(WebsiteAuthorityError):
            self.start(reset_review=review["token"], confirmed=True)
        self.draft.publish_status = "pr_closed"
        self.draft.save(update_fields=["publish_status"])
        self.reviewed()
        blocked.refresh_from_db()
        self.assertEqual(blocked.status, "blocked")
