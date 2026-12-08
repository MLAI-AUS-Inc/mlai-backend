"""The website owner, staff action, paired server evidence and producer must agree on one run."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock, patch
from urllib.parse import urlencode
from uuid import uuid4

from django.core.cache import cache
from django.db import close_old_connections, connections
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from core.models import User
from workflow_runs.models import ContentFactoryRun
from . import setup_authorization_incident as incident
from . import staff_console, staff_operation_actions, staff_setup_recovery as recovery
from .founder_journey_testing import _connect, make_history_free_org
from .website_models import WebsiteConnectionOperation as Operation
from .website_prepare import advance_prepare


@override_settings(
    MY_STARTUP_STAFF_CONSOLE_ENABLED=True,
    CONTENT_FACTORY_URL="https://worker.example.test",
    CONTENT_FACTORY_API_KEY="example-service-test-key",
)
class StaffSetupRecoveryTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.site = make_history_free_org()
        self.org, self.config = self.site.organization, self.site.config
        self.website, _ = _connect(self.org, self.config, repo="example/site")
        self.website.authorized_by = self.site.owner
        self.website.repository_id = 100001
        self.website.save(update_fields=["authorized_by", "repository_id"])
        self.staff = User.objects.create_superuser(email=uuid4().hex + "@staff.example.test")
        self.runid, self.sha = str(uuid4()), "a" * 40
        self.workflow = Operation.objects.create(
            connection=self.website,
            generation=self.website.generation,
            action="workflow",
            state="blocked",
            idempotency_key=str(uuid4()),
            payload={
                "attempt": 1,
                "deletion_epoch": 0,
                "run_id": self.runid,
                "expected_source_sha": self.sha,
            },
        )
        self.parent = Operation.objects.create(
            connection=self.website,
            generation=self.website.generation,
            action="prepare",
            state="stopped",
            idempotency_key=str(uuid4()),
            payload={
                "company_id": str(self.site.company.pk),
                "attempt": 3,
                "requested_by_user_id": str(self.site.owner.pk),
            },
            receipt={
                "status": "stopped",
                "reason_code": recovery.ERROR,
                "current_step": "setup",
                "child_run_id": self.runid,
                "last_child_run_id": self.runid,
                "setup_run_id": self.runid,
                "setup_dispatch_run_ids": [self.runid],
                "child_runs": 3,
                "failures_total": 2,
            },
        )
        self.params = {
            "domain": self.org.domain,
            "github_repo": self.website.github_repo,
            "website_connection_id": str(self.website.pk),
            "connection_generation": self.website.generation,
            "repository_id": self.website.repository_id,
            "operation_id": str(self.workflow.pk),
            "operation_attempt": 1,
            "deletion_epoch": 0,
            "expected_source_sha": self.sha,
        }
        self.run = ContentFactoryRun.objects.create(
            run_id=self.runid,
            organization=self.org,
            domain=self.org.domain,
            workflow="article_system_setup",
            status="failed",
            current_step=recovery.STEP,
            resume_available=True,
            run_request={
                **self.params,
                "workflow": "article_system_setup",
                "roo_points_cost": 0,
                "roo_points_required": 0,
                "roo_points_authorized": True,
                "roo_points_billing_status": "free",
                "roo_points_action": "article_system_setup",
            },
            result={"error_code": recovery.ERROR, "generation": 0, "state_version": 13},
        )
        self.capture_time = timezone.now()
        self.run.save(update_fields=["updated_at"])
        self.raw = self.capture({**self.params, "action": "read", "run_id": self.runid})
        self.parsed = incident.parse_capture(self.raw)
        self.proof = {
            "version": 1,
            "workflow": "article_system_setup",
            "failed_step": recovery.STEP,
            "error_code": recovery.ERROR,
            "state_version": 13,
            "generation": 0,
            "lease_released": True,
            "pre_spend": True,
            "evidence_sha256": "d" * 64,
            **{
                k: self.parsed[k]
                for k in (
                    "run_id",
                    "connection_id",
                    "connection_generation",
                    "repository_id",
                    "operation_id",
                    "operation_attempt",
                    "deletion_epoch",
                    "source_sha",
                )
            },
        }

    def capture(self, query):
        ts = self.capture_time.isoformat()
        lines = [
            "date - ERROR - Internal Server Error: /api/content-factory/connections/authorize",
            "psycopg.errors.DeadlockDetected: deadlock detected",
            'CONTEXT: while locking tuple (0,1) in relation "content_factory_website_connection"',
            '  File "/app/content_factory/website_views.py", line 1, in get',
            '  File "/app/content_factory/website_connections.py", line 1, in authority_guard',
            "django.db.utils.OperationalError: deadlock detected",
            f"request_complete request_id=test-id worker_pid=1 method=GET path=/api/content-factory/connections/authorize?{urlencode(query)} status=500 duration_ms=1.2",
        ]
        return ("\n".join(ts + " " + line for line in lines) + "\n").encode()

    def action(self, *, run_id=None, key=None, actor=None, **extras):
        return staff_console.perform_action(
            self.org.pk,
            {
                "operationId": str(self.parent.pk),
                "action": recovery.ACTION,
                "runId": run_id or self.runid,
                "idempotencyKey": key or str(uuid4()),
                "note": "Verified scoped authorization incident.",
                **extras,
            },
            by_user=actor or self.staff,
        )

    def attest(self):
        self.assertFalse(incident.record(self.raw, apply=False)["stored"])
        self.assertTrue(incident.record(self.raw, apply=True)["stored"])

    def test_import_is_bound_to_one_access_trace_and_stopped_source(self):
        self.assertFalse(recovery.ACTION in staff_operation_actions.offered(self.parent)["actions"])
        for bad in (
            self.raw.replace(b"status=500", b"status=403"),
            self.raw.replace(b"DeadlockDetected", b"OtherError"),
            self.raw.replace(b"action=read", b"action=setup"),
            self.raw + self.raw,
        ):
            with self.assertRaises(ValueError):
                incident.record(bad, apply=True)
        with self.assertRaises(ValueError):
            incident.record(self.raw.replace(self.sha.encode(), b"b" * 40), apply=True)
        self.attest()
        self.assertTrue(incident.record(self.raw, apply=True)["stored"])
        self.assertIn(recovery.ACTION, staff_operation_actions.offered(self.parent)["actions"])
        self.workflow.refresh_from_db()
        self.assertEqual(
            self.workflow.receipt[incident.INCIDENT]["capture_sha256"], hashlib.sha256(self.raw).hexdigest()
        )

    def test_uncertain_response_is_not_dispatched_again_and_scheduler_follows_exact_child(self):
        self.attest()
        key = str(uuid4())
        with patch.object(recovery, "fetch_evidence", return_value=self.proof), patch(
            "content_factory.vibe_marketing_views.VibeMarketingRunControlView.post",
            side_effect=TimeoutError(),
        ) as send:
            result = self.action(key=key)
            self.assertEqual(result[:2], self.action(key=key)[:2])
            self.assertEqual(self.action()[1]["status"], "pending")
            self.assertEqual(send.call_count, 1)
            (req,) = send.call_args.args
            runid, action = send.call_args.kwargs["run_id"], send.call_args.kwargs["action"]
            self.assertEqual((req.user.pk, runid, action), (self.site.owner.pk, self.runid, "resume"))
            self.assertEqual(
                req.staff_setup_recovery.wire(),
                {"version": 1, "evidence_sha256": self.proof["evidence_sha256"]},
            )
        self.run.refresh_from_db()
        self.assertEqual(self.run.run_request["roo_points_cost"], 0)
        from .website_prepare import _prepare_context

        self.assertEqual(_prepare_context(self.parent)[2].pk, self.site.owner.pk)
        now = timezone.now() + timedelta(minutes=3)
        with patch(
            "content_factory.staff_setup_recovery.fetch_evidence",
            return_value={
                "run_id": self.runid,
                "workflow": "article_system_setup",
                "generation": 0,
                "status": "blocked",
            },
        ):
            self.assertEqual(
                advance_prepare(self.parent.pk, now=now).receipt[recovery.CLAIM]["state"],
                "awaiting_confirmation",
            )
        self.run.run_request["operation_attempt"] = 2
        self.run.save(update_fields=["run_request"])
        with patch(
            "content_factory.staff_setup_recovery.fetch_evidence",
            return_value={
                "run_id": self.runid,
                "workflow": "article_system_setup",
                "generation": 1,
                "state_version": 14,
                recovery.CLAIM: {"version": 1, "evidence_sha256": self.proof["evidence_sha256"]},
                "status": "awaiting_approval",
                "result": {"article_system_setup": {"status": "code_review_ready"}},
            },
        ):
            after = advance_prepare(self.parent.pk, now=now + timedelta(minutes=3))
        self.assertEqual(
            (after.state, after.receipt["user_action"]["id"], after.receipt["child_runs"]),
            ("needs_user", "review_setup", 3),
        )
        self.assertEqual(after.receipt["failures_total"], 2)
        self.assertEqual(after.payload["attempt"], 3)
        self.assertEqual(ContentFactoryRun.objects.filter(organization=self.org).count(), 1)
        self.assertEqual(self.action()[1]["receipt"]["state"], "review")

    @contextmanager
    def worker(self, worker_response):
        with patch(
            "content_factory.website_connections.read_repository_native_target",
            return_value={
                "id": self.website.repository_id,
                "full_name": self.website.github_repo,
                "default_branch": "main",
            },
        ), patch(
            "content_factory.website_connections.verify_repository_head", side_effect=lambda _, sha: sha
        ) as source, patch.object(recovery, "fetch_evidence", return_value=self.proof), patch(
            "content_factory.vibe_marketing_views.http_client.post", return_value=worker_response
        ) as send:
            yield source, send

    def test_original_founder_view_posts_only_private_resume_and_records_accepted_receipt(self):
        self.attest()
        worker_response = Mock(status_code=202, content=b"accepted")
        marker = {"version": 1, "evidence_sha256": self.proof["evidence_sha256"]}
        worker_response.json.return_value = {
            "status": "queued",
            "workflow": "article_system_setup",
            "run_id": self.runid,
            "staff_setup_recovery_v1": marker,
        }
        with self.worker(worker_response) as (source, send):
            response = self.action()
        self.assertEqual(response[1]["status"], "done", response)
        self.assertEqual(source.call_args.args[1], self.sha)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(
            send.call_args.args, (f"https://worker.example.test/api/runs/{self.runid}/staff-setup-recovery",)
        )
        body = send.call_args.kwargs["json"]
        self.assertEqual(body["operation_id"], str(self.workflow.pk))
        self.assertEqual(body["operation_attempt"], 2)
        self.assertEqual(body[recovery.CLAIM], marker)
        self.run.refresh_from_db()
        self.assertEqual(self.run.run_request["operation_attempt"], 2)
        self.assertEqual(self.run.run_request["roo_points_cost"], 0)

    def test_old_worker_does_not_acknowledge_or_requeue(self):
        self.attest()
        response = Mock(status_code=404, content=b"missing", text="Not Found")
        response.json.return_value = {"detail": "Not Found"}
        with self.worker(response) as (_, send):
            refusal = self.action()[1]
            self.assertEqual(
                (refusal["status"], refusal["reason"], refusal["receipt"]["state"]),
                ("refused", "setup_recovery_refused", "refused"),
            )
            self.assertEqual(self.action()[1], refusal)
            self.assertEqual(send.call_count, 1)
        self.parent.refresh_from_db()
        self.assertEqual((self.parent.state, self.parent.next_attempt_at), ("needs_attention", None))
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "failed")

    def test_unverified_success_stays_pending(self):
        self.attest()
        response = Mock(status_code=200, content=b"unverified")
        response.json.return_value = {
            "status": "queued",
            "run_id": self.runid,
            recovery.CLAIM: {"version": True, "evidence_sha256": "d" * 64},
        }
        with self.worker(response) as (_, send):
            self.assertEqual(self.action()[1]["status"], "pending")
            self.assertEqual(self.action()[1]["status"], "pending")
            self.assertEqual(send.call_count, 1)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "failed")

    def test_changed_original_attempt_cannot_be_reused(self):
        self.attest()
        response = Mock()

        def raced(run):
            self.workflow.state = "running"
            self.workflow.payload["attempt"] = 2
            self.workflow.save(update_fields=["state", "payload"])
            return self.proof

        with self.worker(response) as (_, send), patch.object(recovery, "fetch_evidence", side_effect=raced):
            self.assertEqual(self.action()[1]["status"], "refused")
            send.assert_not_called()
        self.workflow.refresh_from_db()
        self.assertEqual(self.workflow.payload["attempt"], 2)

    @override_settings(ARTICLES_SINGLE_SOURCE_RESOLVER_ENABLED=True)
    def test_read_policy_cannot_follow_a_changed_source_for_staff_continuation(self):
        from .website_contract import WebsiteAuthorityError

        self.attest()
        with self.worker(Mock()) as (source, send):
            source.side_effect = WebsiteAuthorityError("website_source_changed", "Source changed.")
            self.assertEqual(self.action()[1]["status"], "refused")
            send.assert_not_called()
        self.workflow.refresh_from_db()
        self.assertEqual(self.workflow.payload["attempt"], 1)

    def test_owner_cannot_turn_generic_action_into_private_recovery(self):
        from .vibe_marketing_views import _call_content_factory_run_action

        response = Mock(status_code=200, content=b"normal")
        response.json.return_value = {"status": "queued"}
        with patch("content_factory.vibe_marketing_views.http_client.post", return_value=response) as send:
            _call_content_factory_run_action(
                run_id=self.runid,
                workflow=self.run.workflow,
                action="cancel",
                payload={recovery.CLAIM: {"version": 1, "evidence_sha256": "d" * 64}},
            )
        self.assertEqual(send.call_args.args, (f"https://worker.example.test/api/runs/{self.runid}/cancel",))
        self.assertNotIn(recovery.CLAIM, send.call_args.kwargs["json"])

    def test_unknown_response_becomes_visible_hold_and_late_confirmed_child_completes(self):
        self.attest()
        with patch.object(recovery, "fetch_evidence", return_value=self.proof), patch(
            "content_factory.vibe_marketing_views.VibeMarketingRunControlView.post",
            side_effect=TimeoutError(),
        ) as send:
            self.action()
            after = timezone.now() + timedelta(minutes=17)
            with patch("content_factory.staff_setup_recovery.fetch_evidence", return_value={}):
                held = advance_prepare(self.parent.pk, now=after)
            self.assertEqual((held.state, self.action()[1]["status"]), ("needs_attention", "refused"))
            self.run.run_request["operation_attempt"] = 2
            self.run.save(update_fields=["run_request"])
            observed = {
                "run_id": self.runid,
                "workflow": "article_system_setup",
                "generation": 1,
                "state_version": 14,
                recovery.CLAIM: {"version": 1, "evidence_sha256": self.proof["evidence_sha256"]},
                "status": "awaiting_approval",
                "result": {"article_system_setup": {"status": "code_review_ready"}},
            }
            with patch("content_factory.staff_setup_recovery.fetch_evidence", return_value=observed):
                review = advance_prepare(self.parent.pk, now=after + timedelta(hours=2))
                self.assertEqual(review.state, "needs_user")
                observed.update(status="completed")
                observed["result"]["merge_status"] = "merged"
                done = advance_prepare(self.parent.pk, now=after + timedelta(hours=2, minutes=3))
            self.assertEqual((done.state, done.receipt[recovery.CLAIM]["state"]), ("completed", "completed"))
            self.assertEqual(send.call_count, 1)

    def test_billing_authority_cannot_be_replaced_for_a_paid_or_released_setup(self):
        self.attest()
        for changed in (
            {"roo_points_authorized": False},
            {"roo_points_billing_status": "refunded"},
            {"roo_points_required": 3},
        ):
            original = self.run.run_request.copy()
            self.run.run_request.update(changed)
            self.run.save(update_fields=["run_request"])
            with patch.object(recovery, "fetch_evidence") as get:
                self.assertEqual(self.action()[1]["reason"], "original_setup_billing_required")
                get.assert_not_called()
            self.run.run_request = original
        self.run.save(update_fields=["run_request"])

    def test_normal_prepare_retry_and_source_wakeup_keep_original_child(self):
        from .website_operations import prepare_receipt
        from .website_prepare import start_prepare, wake_prepare_for_source

        self.attest()
        self.parent.idempotency_key = f"{self.website.pk}:prepare:{self.website.generation}"
        self.parent.save(update_fields=["idempotency_key"])
        with patch.object(recovery, "fetch_evidence", return_value=self.proof), patch(
            "content_factory.vibe_marketing_views.VibeMarketingRunControlView.post",
            side_effect=TimeoutError(),
        ):
            self.action()
        self.parent.refresh_from_db()
        with patch("content_factory.website_prepare._cancel_prepare_child") as cancel:
            same = start_prepare(
                self.config, company_id=self.site.company.pk, user=self.site.owner, retry=True
            )
            self.assertEqual(same.pk, self.parent.pk)
            self.assertIsNone(
                wake_prepare_for_source(
                    self.website.pk, organization_id=self.org.pk, owned_merge_run_id=self.runid
                )
            )
            cancel.assert_not_called()
        self.parent.refresh_from_db()
        self.assertEqual(
            (self.parent.payload["attempt"], self.parent.receipt["child_run_id"]), (3, self.runid)
        )
        self.assertFalse(prepare_receipt(self.parent)["owner_can_retry"])
        self.assertNotIn(recovery.CLAIM, prepare_receipt(self.parent))
        self.assertIn(recovery.CLAIM, self.parent.receipt)

    def test_owner_stop_ends_recovery_so_prepare_starts_a_new_attempt(self):
        from .website_prepare import start_prepare

        self.attest()
        self.parent.idempotency_key = f"{self.website.pk}:prepare:{self.website.generation}"
        self.parent.save(update_fields=["idempotency_key"])
        with patch.object(recovery, "fetch_evidence", return_value=self.proof), patch(
            "content_factory.vibe_marketing_views.VibeMarketingRunControlView.post",
            side_effect=TimeoutError(),
        ):
            self.action()
        self.parent.refresh_from_db()
        self.assertTrue(recovery.retains_child(self.parent))
        attempt = self.parent.payload["attempt"]
        self.parent.state = "cancelled"
        self.parent.receipt = {**self.parent.receipt, "status": "cancelled_by_user"}
        self.parent.save(update_fields=["state", "receipt"])
        with patch("content_factory.website_prepare._cancel_prepare_child"):
            fresh = start_prepare(
                self.config, company_id=self.site.company.pk, user=self.site.owner, retry=True
            )
        fresh.refresh_from_db()
        self.assertEqual(fresh.pk, self.parent.pk)
        self.assertEqual(fresh.state, "pending")
        self.assertEqual(fresh.payload["attempt"], attempt + 1)
        self.assertIsNone(fresh.receipt["child_run_id"])
        self.assertEqual(fresh.receipt[recovery.CLAIM]["state"], "ended_by_owner_stop")
        self.assertFalse(recovery.retains_child(fresh))

    def test_wakeup_cannot_overwrite_a_recovery_claimed_after_its_initial_read(self):
        from . import website_prepare

        self.attest()
        self.parent.idempotency_key = f"{self.website.pk}:prepare:{self.website.generation}"
        self.parent.save(update_fields=["idempotency_key"])
        stale_values = website_prepare._source_recheck_values

        def interleave(op, **options):
            values = stale_values(op, **options)
            self.assertEqual(self.action()[1]["status"], "pending")
            return values

        with patch.object(recovery, "fetch_evidence", return_value=self.proof), patch(
            "content_factory.vibe_marketing_views.VibeMarketingRunControlView.post",
            side_effect=TimeoutError(),
        ), patch.object(website_prepare, "_source_recheck_values", side_effect=interleave) as wake:
            self.assertIsNone(
                website_prepare.wake_prepare_for_source(
                    self.website.pk, organization_id=self.org.pk, owned_merge_run_id=self.runid
                )
            )
            wake.assert_called_once()
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.receipt[recovery.CLAIM]["state"], "awaiting_confirmation")
        self.assertEqual(self.parent.receipt["child_run_id"], self.runid)

    def test_verified_django_merge_follows_the_matching_pr_only(self):
        from .vibe_marketing_views import _save_setup_merge_result

        self.attest()
        with patch.object(recovery, "fetch_evidence", return_value=self.proof), patch(
            "content_factory.vibe_marketing_views.VibeMarketingRunControlView.post",
            side_effect=TimeoutError(),
        ):
            self.action()
        self.run.run_request["operation_attempt"] = 2
        self.run.result.update(pr_url="https://github.com/example/site/pull/5", pr_number=5)
        self.run.save(update_fields=["run_request", "result"])
        _save_setup_merge_result(self.run, checks_status="passed")
        now = timezone.now() + timedelta(minutes=3)
        observed = {
            "run_id": self.runid,
            "workflow": "article_system_setup",
            "generation": 1,
            "state_version": 20,
            recovery.CLAIM: {"version": 1, "evidence_sha256": self.proof["evidence_sha256"]},
            "status": "awaiting_approval",
            "result": {
                "article_system_setup": {
                    "status": "code_review_ready",
                    "pr_url": "https://github.com/example/site/pull/4",
                    "pr_number": 4,
                }
            },
        }
        with patch.object(recovery, "fetch_evidence", return_value=observed):
            wrong = advance_prepare(self.parent.pk, now=now)
            self.assertEqual(wrong.state, "needs_user")
            observed["result"]["article_system_setup"].update(pr_url=self.run.result["pr_url"], pr_number=5)
            done = advance_prepare(self.parent.pk, now=now + timedelta(minutes=3))
        self.assertEqual((done.state, done.receipt["merged_setup_run_id"]), ("completed", self.runid))

    def test_daily_pr_cap_and_current_consent_still_apply(self):
        self.attest()
        with patch(
            "content_factory.failure_policy_engine.pull_request_cap_reached", return_value=True
        ), patch.object(recovery, "fetch_evidence") as get:
            self.assertEqual(self.action()[1]["reason"], "pull_request_cap")
            get.assert_not_called()

    def test_changed_scope_stale_evidence_nonstaff_and_supplied_controls_refused(self):
        from community_chat.admin_access import AdminError

        with self.assertRaises(AdminError):
            self.action(actor=self.site.owner)
        self.attest()
        for controls in ({"resetAttemptCap": True}, {"staff_setup_recovery_v1": self.proof}):
            with self.assertRaises(ValueError):
                self.action(**controls)
        with patch.object(recovery, "fetch_evidence") as get, patch(
            "content_factory.vibe_marketing_views.VibeMarketingRunControlView.post"
        ) as send:
            self.assertEqual(self.action(run_id=str(uuid4()))[1]["status"], "refused")
            get.assert_not_called()
            for invalid in (
                {"pre_spend": False},
                {"lease_released": False},
                {"state_version": 14},
                {"generation": True},
                {"source_sha": "e" * 40},
                {"operation_attempt": 2},
                {"run_id": str(uuid4())},
                {"version": True},
            ):
                get.return_value = {**self.proof, **invalid}
                self.assertEqual(self.action()[1]["status"], "refused")
            self.website.generation += 1
            self.website.save(update_fields=["generation"])
            self.assertEqual(self.action()[1]["status"], "refused")
            send.assert_not_called()

    @skipUnlessDBFeature("has_select_for_no_key_update")
    def test_two_distinct_claimants_dispatch_once_after_parallel_service_reads(self):
        self.attest()
        gate = Barrier(2)

        def proof(_):
            gate.wait(timeout=8)
            return self.proof

        def submit(_):
            close_old_connections()
            try:
                op = Operation.objects.get(pk=self.parent.pk)
                return recovery.execute(
                    op, data={"runId": self.runid, "note": "verified"}, by_user=self.staff, key=str(uuid4())
                )
            finally:
                connections.close_all()

        with patch.object(recovery, "fetch_evidence", side_effect=proof), patch(
            "content_factory.vibe_marketing_views.VibeMarketingRunControlView.post"
        ) as send, ThreadPoolExecutor(2) as pool:
            rows = list(pool.map(submit, range(2)))
        self.assertEqual(send.call_count, 1)
        self.assertEqual([row["receipt"]["runId"] for row in rows], [self.runid, self.runid])
