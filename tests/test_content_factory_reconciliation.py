"""
Reconciliation sweep guards.

content-factory's callback outbox gives up after ~2 hours of retries, so a
terminal event can be permanently lost while the local run stays
queued/running forever; dispatch failures also leave local vibe-marketing-*
placeholder runs content-factory never accepted. The sweep must adopt the
remote truth for stuck runs, fail honestly what content-factory has no
record of, never probe placeholder ids (probing unknown ids creates ghost
artifact dirs on content-factory), and throttle itself so the every-minute
scheduler tick stays cheap.
"""
from datetime import timedelta
from io import StringIO
import json
from unittest.mock import patch

import requests

from django.test import TestCase, override_settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from content_factory.reconciliation import (
    MISSING_REMOTE_FAILURE_ERROR,
    PLACEHOLDER_FAILURE_ERROR,
    _finalize_run_failure,
    preview_discovery_reconciliation,
    run_content_factory_reconciliation_sweep,
)
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus


def _make_run(run_id, *, workflow="direct_generate", status=ContentFactoryRunStatus.RUNNING, age_minutes=90):
    from content_factory.models import OrganizationContentConfig
    from organizations.models import Organization
    from tests.website_fixtures import bind_config_fixture
    org, _ = Organization.objects.get_or_create(domain='example.com', defaults={'name': 'Example'})
    config, _ = OrganizationContentConfig.objects.get_or_create(organization=org)
    from content_factory.website_connections import contract_for
    binding = contract_for(config.website_connection) if config.website_connection_id else bind_config_fixture(config)
    run = ContentFactoryRun.objects.create(
        organization=org, run_request=binding,
        run_id=run_id,
        workflow=workflow,
        domain="example.com",
        status=status,
    )
    # updated_at is auto_now; push it into the past via queryset update.
    ContentFactoryRun.objects.filter(pk=run.pk).update(
        updated_at=timezone.now() - timedelta(minutes=age_minutes)
    )
    run.refresh_from_db()
    return run


class _FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


@override_settings(CONTENT_FACTORY_URL="http://cf.test", CONTENT_FACTORY_API_KEY="test-key")
class NightlyRefreshReconciliationTests(TestCase):
    def make_nightly(self, identifier="nightly", **changes):
        run = _make_run(identifier, workflow="island_refresh")
        request = {"run_id": identifier, "workflow": "island_refresh", "domain": "example.com",
                   "request_source": "mlai_backend_scheduler", "include_expansion": True,
                   "island_refresh_recovery_version": 1, "client_request_id": "island-refresh:original"}
        request.update(changes)
        ContentFactoryRun.objects.filter(pk=run.pk).update(run_request=request)
        run.refresh_from_db()
        return run

    def activation(self):
        return override_settings(CONTENT_FACTORY_NIGHTLY_REFRESH_RECONCILIATION_SINCE=
                                 (timezone.now() - timedelta(hours=2)).isoformat())

    def test_default_disabled_and_invalid_boundaries_do_not_admit_nightly_runs(self):
        run = self.make_nightly()
        before = ContentFactoryRun.objects.values().get(pk=run.pk)
        for boundary in ("", "disabled", "bad", None, "2026-11-02", "2026-11-02T10:00:00"):
            with self.subTest(boundary=boundary), override_settings(CONTENT_FACTORY_NIGHTLY_REFRESH_RECONCILIATION_SINCE=boundary), \
                    patch("content_factory.reconciliation.requests.get") as get:
                self.assertEqual(run_content_factory_reconciliation_sweep()["checked"], 0)
                get.assert_not_called()
        self.assertEqual(ContentFactoryRun.objects.values().get(pk=run.pk), before)

    def test_only_new_versioned_scope_is_polled_and_original_request_survives(self):
        since = timezone.now() - timedelta(hours=2)
        history = self.make_nightly("history")
        ContentFactoryRun.objects.filter(pk=history.pk).update(created_at=since - timedelta(seconds=1))
        self.make_nightly("unmarked", island_refresh_recovery_version=None)
        self.make_nightly("paid", request_source="roo_slackbot", island_research_brief={"subject": "paid"})
        eligible = self.make_nightly("admitted")
        ContentFactoryRun.objects.filter(pk=eligible.pk).update(created_at=since)
        before_others = list(ContentFactoryRun.objects.exclude(pk=eligible.pk).order_by("pk").values())
        identity = (eligible.organization_id, eligible.domain, eligible.github_repo, eligible.slack_user_id, eligible.run_request)
        response = _FakeResponse(200, {"run_id": eligible.run_id, "workflow": "island_refresh", "status": "completed"})
        with override_settings(CONTENT_FACTORY_NIGHTLY_REFRESH_RECONCILIATION_SINCE=since.isoformat()), \
                patch("content_factory.reconciliation.requests.get", return_value=response) as get, \
                patch("content_factory.reconciliation.requests.post", side_effect=AssertionError("Worker control")):
            summary = run_content_factory_reconciliation_sweep()
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["adopted"], 1)
        get.assert_called_once()
        self.assertIn(eligible.run_id, get.call_args.args[0])
        self.assertEqual(list(ContentFactoryRun.objects.exclude(pk=eligible.pk).order_by("pk").values()), before_others)
        eligible.refresh_from_db()
        self.assertEqual(eligible.status, "completed")
        self.assertEqual((eligible.organization_id, eligible.domain, eligible.github_repo, eligible.slack_user_id, eligible.run_request), identity)

    def test_malformed_or_authority_bearing_saved_requests_are_unchanged(self):
        from content_factory.nightly_refresh_reconciliation import admitted_nightly_refresh
        cases = [{"island_refresh_recovery_version": True}, {"include_expansion": "true"},
                 {"run_id": "foreign"}, {"domain": "../invalid"}, {"workflow": "auto_discovery"},
                 {"island_research_brief": None}, {"github_repo": None}, {"connection_generation": None},
                 {"expected_source_sha": "a" * 40}, {"goal_budget": {}}, {"roo_points_authorized": True}]
        for index, changes in enumerate(cases):
            run = self.make_nightly(f"refused-{index}", **changes)
            self.assertFalse(admitted_nightly_refresh(run), changes)
        removed_owner = self.make_nightly("removed-owner")
        ContentFactoryRun.objects.filter(pk=removed_owner.pk).update(organization=None)
        removed_owner.refresh_from_db()
        self.assertFalse(admitted_nightly_refresh(removed_owner))
        before = list(ContentFactoryRun.objects.order_by("pk").values())
        with self.activation(), patch("content_factory.reconciliation.requests.get") as get:
            self.assertEqual(run_content_factory_reconciliation_sweep(limit=100)["checked"], 0)
        get.assert_not_called()
        self.assertEqual(list(ContentFactoryRun.objects.order_by("pk").values()), before)

    def test_stale_remote_heartbeat_never_uses_article_worker_control(self):
        run = self.make_nightly()
        response = _FakeResponse(200, {"run_id": run.run_id, "status": "running",
                                      "last_progress_at": (timezone.now() - timedelta(hours=3)).isoformat()})
        with self.activation(), patch("content_factory.reconciliation.requests.get", return_value=response), \
                patch("content_factory.reconciliation.requests.post", side_effect=AssertionError("Worker control")):
            summary = run_content_factory_reconciliation_sweep()
        self.assertEqual(summary["remote_active"], 1)
        self.assertEqual(summary["recovery_requested"], 0)

    def test_foreign_remote_identity_and_changed_local_scope_cannot_be_adopted(self):
        from content_factory.reconciliation import _adopt_remote_payload
        run = self.make_nightly()
        for changes in ({"run_id": "foreign"}, {"workflow": "auto_discovery"}, {"domain": "foreign.test"},
                        {"run_request": {"domain": "foreign.test"}}, {"github_repo": "foreign/site"}):
            before = ContentFactoryRun.objects.values().get(pk=run.pk)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                _adopt_remote_payload(run, {"status": "completed", **changes})
            self.assertEqual(ContentFactoryRun.objects.values().get(pk=run.pk), before)
        ContentFactoryRun.objects.filter(pk=run.pk).update(run_request={**run.run_request, "island_research_brief": {}})
        with self.assertRaises(ValueError):
            _adopt_remote_payload(run, {"status": "completed"})
        self.assertFalse(_finalize_run_failure(run.run_id, error="gone", outcome="missing_on_remote", now=timezone.now()))

    def test_owner_cancellation_wins_remote_status_race(self):
        run = self.make_nightly()
        def remote(*args, **kwargs):
            ContentFactoryRun.objects.filter(pk=run.pk).update(status="cancelled")
            return _FakeResponse(200, {"run_id": run.run_id, "status": "completed"})
        with self.activation(), patch("content_factory.reconciliation.requests.get", side_effect=remote):
            run_content_factory_reconciliation_sweep()
        run.refresh_from_db()
        self.assertEqual(run.status, "cancelled")

    def test_confirmed_missing_free_refresh_fails_without_refund_path(self):
        run = self.make_nightly()
        with self.activation(), patch("content_factory.reconciliation.requests.get", return_value=_FakeResponse(404)), \
                patch("content_factory.reconciliation._refund_failed_run", side_effect=AssertionError("Free refresh refund")):
            summary = run_content_factory_reconciliation_sweep()
        run.refresh_from_db()
        self.assertEqual(summary["failed_missing"], 1)
        self.assertEqual(run.status, "failed")
        self.assertFalse(run.result["reconciliation_refund_pending"])

    def test_preview_is_bounded_read_only_and_discloses_refused_scope(self):
        from content_factory.nightly_refresh_reconciliation import preview_nightly_refresh_reconciliation
        for index in range(3):
            self.make_nightly(f"preview-{index}")
        self.make_nightly("bad-scope", github_repo=None)
        before = list(ContentFactoryRun.objects.order_by("pk").values())
        since = (timezone.now() - timedelta(hours=2)).isoformat()
        with patch("requests.sessions.Session.request", side_effect=AssertionError("Network")), \
                patch("content_factory.reconciliation.run_content_factory_reconciliation_sweep", side_effect=AssertionError("Mutation")):
            result = preview_nightly_refresh_reconciliation(created_since=since, limit=2)
            out = StringIO()
            call_command("preview_nightly_refresh_reconciliation", "--created-since", since, "--limit", "100", stdout=out)
        self.assertEqual(result["candidate_rows"], 4)
        self.assertEqual(result["inspected"], 2)
        self.assertEqual(result["selected"], 2)
        all_rows = json.loads(out.getvalue())
        self.assertEqual(all_rows["selected"], 3)
        self.assertEqual(all_rows["refused_scope"], 1)
        self.assertNotIn("example.com", out.getvalue())
        self.assertEqual(list(ContentFactoryRun.objects.order_by("pk").values()), before)
        for boundary, limit in (("bad", 10), ("2026-11-02T10:00:00", 10), (since, 0), (since, 101)):
            with self.subTest(boundary=boundary, limit=limit), self.assertNumQueries(0), self.assertRaises(CommandError):
                call_command("preview_nightly_refresh_reconciliation", "--created-since", boundary, "--limit", str(limit))


@override_settings(CONTENT_FACTORY_URL="http://cf.test", CONTENT_FACTORY_API_KEY="test-key")
class ReconciliationSweepTests(TestCase):
    def test_what_was_ordered_outlives_an_answer_that_does_not_repeat_it(self):
        """The worker says how a draft is getting on, not what it was asked for. The founder still needs that: for the
        list, for "Try again", and so that the topic is free again when nothing came of it."""
        run = _make_run("a-draft")
        ordered = {"client_request_id": "an-order", "delivery_mode": "content_only", "delivery_mode_confirmed": True,
                   "topic": "How to pick a street tree", "target_keyword": "street trees", "author_id": "7",
                   "roo_points_cost": 12}
        for status in ("running", "failed", "completed"):
            with self.subTest(status):
                ContentFactoryRun.objects.filter(pk=run.pk).update(
                    run_request=ordered, status="running", reconciled_at=None, updated_at=timezone.now() - timedelta(hours=1))
                said = {"run_id": run.run_id, "workflow": "direct_generate", "status": status,
                        "last_progress_at": timezone.now().isoformat()}
                with patch("content_factory.reconciliation.requests.get", return_value=_FakeResponse(200, said)):
                    run_content_factory_reconciliation_sweep()
                run.refresh_from_db()
                self.assertEqual((run.status, run.run_request), (status, ordered))

    def test_placeholder_run_fails_without_probing_content_factory(self):
        _make_run("vibe-marketing-direct_generate-abc123", status=ContentFactoryRunStatus.QUEUED)

        with patch("content_factory.reconciliation.requests.get") as mock_get:
            summary = run_content_factory_reconciliation_sweep()

        mock_get.assert_not_called()
        self.assertEqual(summary["failed_placeholder"], 1)
        run = ContentFactoryRun.objects.get(run_id="vibe-marketing-direct_generate-abc123")
        self.assertEqual(run.status, ContentFactoryRunStatus.FAILED)
        self.assertEqual(run.error, PLACEHOLDER_FAILURE_ERROR)
        self.assertFalse(run.resume_available)
        self.assertIsNotNone(run.reconciled_at)
        self.assertEqual(run.result["reconciliation"]["outcome"], "placeholder_never_dispatched")

    def test_stuck_run_adopts_remote_terminal_state(self):
        _make_run("real-run-1", workflow="article_system_setup")
        remote = {
            "run_id": "real-run-1",
            "workflow": "article_system_setup",
            "status": "completed",
            "current_step": "create_pull_request",
            "step_states": {},
        }

        with patch(
            "content_factory.reconciliation.requests.get",
            return_value=_FakeResponse(200, remote),
        ) as mock_get:
            summary = run_content_factory_reconciliation_sweep()

        mock_get.assert_called_once()
        self.assertIn("/api/runs/real-run-1", mock_get.call_args.args[0])
        self.assertEqual(summary["adopted"], 1)
        run = ContentFactoryRun.objects.get(run_id="real-run-1")
        self.assertEqual(run.status, ContentFactoryRunStatus.COMPLETED)
        self.assertEqual(run.current_step, "create_pull_request")
        self.assertIsNotNone(run.reconciled_at)

    def test_remote_external_status_labels_are_normalized(self):
        _make_run("real-run-blocked", workflow="direct_generate")
        remote = {
            "run_id": "real-run-blocked",
            "workflow": "direct_generate",
            "status": "blocked_verification",
        }

        with patch(
            "content_factory.reconciliation.requests.get",
            return_value=_FakeResponse(200, remote),
        ):
            summary = run_content_factory_reconciliation_sweep()

        self.assertEqual(summary["adopted"], 1)
        run = ContentFactoryRun.objects.get(run_id="real-run-blocked")
        self.assertEqual(run.status, ContentFactoryRunStatus.BLOCKED)

    def test_run_missing_on_remote_fails_honestly(self):
        _make_run("real-run-2", workflow="repo_scan", status=ContentFactoryRunStatus.QUEUED)

        with patch(
            "content_factory.reconciliation.requests.get",
            return_value=_FakeResponse(404, {"detail": "Run not found"}),
        ):
            summary = run_content_factory_reconciliation_sweep()

        self.assertEqual(summary["failed_missing"], 1)
        run = ContentFactoryRun.objects.get(run_id="real-run-2")
        self.assertEqual(run.status, ContentFactoryRunStatus.FAILED)
        self.assertEqual(run.error, MISSING_REMOTE_FAILURE_ERROR)
        self.assertEqual(run.result["reconciliation"]["outcome"], "missing_on_remote")

    def test_remote_still_active_leaves_run_alone_and_throttles_reprobe(self):
        _make_run("real-run-3", workflow="direct_generate")
        remote = {"run_id": "real-run-3", "workflow": "direct_generate", "status": "processing",
                  "activity_heartbeat_at": timezone.now().isoformat()}

        with patch(
            "content_factory.reconciliation.requests.get",
            return_value=_FakeResponse(200, remote),
        ) as mock_get:
            first = run_content_factory_reconciliation_sweep()
            second = run_content_factory_reconciliation_sweep()

        # Second sweep must not re-probe within the probe interval.
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(first["remote_active"], 1)
        self.assertEqual(second["checked"], 0)
        run = ContentFactoryRun.objects.get(run_id="real-run-3")
        self.assertEqual(run.status, ContentFactoryRunStatus.RUNNING)

    def test_fresh_runs_are_not_probed(self):
        _make_run("real-run-fresh", age_minutes=5)

        with patch("content_factory.reconciliation.requests.get") as mock_get:
            summary = run_content_factory_reconciliation_sweep()

        mock_get.assert_not_called()
        self.assertEqual(summary["checked"], 0)

    def test_a_start_that_was_turned_down_is_known_after_a_minute(self):
        run = _make_run("turned-down", workflow="article_generation", status=ContentFactoryRunStatus.QUEUED, age_minutes=2)
        ContentFactoryRun.objects.filter(pk=run.pk).update(current_step="queued")
        remote = {"run_id": "turned-down", "workflow": "article_generation", "status": "failed",
                  "current_step": "dispatch_rejected", "error": "Dispatch rejected by backend: website_connection_required",
                  "result": {"status": "failed", "error_code": "dispatch_rejected"}}
        with patch("content_factory.reconciliation.requests.get", return_value=_FakeResponse(200, remote)):
            summary = run_content_factory_reconciliation_sweep()
        self.assertEqual(summary["adopted"], 1)
        run.refresh_from_db()
        self.assertEqual((run.status, run.current_step), (ContentFactoryRunStatus.FAILED, "dispatch_rejected"))

    def test_a_start_that_waits_for_its_turn_is_left_alone_until_it_is_stale(self):
        for number, answer in enumerate((
            _FakeResponse(200, {"run_id": "waits", "workflow": "article_generation", "status": "queued"}),
            _FakeResponse(200), _FakeResponse(404, {"detail": "Run not found"}), _FakeResponse(503),
        )):
            with self.subTest(number=number):
                run = _make_run(f"waits-{number}", workflow="article_generation", status=ContentFactoryRunStatus.QUEUED, age_minutes=2)
                ContentFactoryRun.objects.filter(pk=run.pk).update(current_step="queued")
                with patch("content_factory.reconciliation.requests.get", return_value=answer) as asked, \
                        patch("content_factory.reconciliation.requests.post") as told:
                    summary = run_content_factory_reconciliation_sweep()
                    again = run_content_factory_reconciliation_sweep()
                asked.assert_called_once()
                told.assert_not_called()
                self.assertEqual((summary["remote_active"], summary["errors"], again["checked"]), (1, 0, 0))
                run.refresh_from_db()
                self.assertEqual(run.status, ContentFactoryRunStatus.QUEUED)

    def test_only_a_start_without_any_report_is_asked_about_early(self):
        began = _make_run("began", workflow="article_generation", status=ContentFactoryRunStatus.QUEUED, age_minutes=5)
        ContentFactoryRun.objects.filter(pk=began.pk).update(current_step="fetch_org_config")
        new = _make_run("new", workflow="article_generation", status=ContentFactoryRunStatus.QUEUED, age_minutes=0)
        ContentFactoryRun.objects.filter(pk=new.pk).update(current_step="queued")
        unanswered = _make_run("order-key", workflow="article_generation", status=ContentFactoryRunStatus.QUEUED, age_minutes=5)
        ContentFactoryRun.objects.filter(pk=unanswered.pk).update(
            current_step="queued", run_request={**unanswered.run_request, "client_request_id": "order-key"})
        placeholder = _make_run("vibe-marketing-direct_generate-new", status=ContentFactoryRunStatus.QUEUED, age_minutes=5)
        ContentFactoryRun.objects.filter(pk=placeholder.pk).update(current_step="queued")
        with patch("content_factory.reconciliation.requests.get") as asked:
            summary = run_content_factory_reconciliation_sweep()
        asked.assert_not_called()
        self.assertEqual((summary["checked"], summary["failed_placeholder"]), (0, 0))

    def test_terminal_runs_are_not_probed(self):
        _make_run("real-run-done", status=ContentFactoryRunStatus.COMPLETED)

        with patch("content_factory.reconciliation.requests.get") as mock_get:
            summary = run_content_factory_reconciliation_sweep()

        mock_get.assert_not_called()
        self.assertEqual(summary["checked"], 0)

    def test_workflows_outside_durable_read_are_skipped(self):
        # Unreviewed workflow recovery contracts stay outside this sweep.
        _make_run("real-run-autofill", workflow="startup_autofill")

        with patch("content_factory.reconciliation.requests.get") as mock_get:
            summary = run_content_factory_reconciliation_sweep()

        mock_get.assert_not_called()
        self.assertEqual(summary["checked"], 0)
        run = ContentFactoryRun.objects.get(run_id="real-run-autofill")
        self.assertEqual(run.status, ContentFactoryRunStatus.RUNNING)

    def test_discovery_requires_an_aware_explicit_activation_boundary(self):
        _make_run("discovery-disabled", workflow="auto_discovery")
        for boundary in ("", None, "disabled", "invalid", "2026-11-02", "2026-11-02T10:00:00", "2026-99-99T00:00:00Z"):
            with self.subTest(boundary=boundary), override_settings(CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE=boundary), \
                    patch("content_factory.reconciliation.requests.get") as get:
                self.assertEqual(run_content_factory_reconciliation_sweep()["checked"], 0)
                get.assert_not_called()

    def test_discovery_boundary_preserves_history_and_adopts_new_terminal_result(self):
        since = timezone.now() - timedelta(hours=2)
        historical = _make_run("discovery-history", workflow="auto_discovery")
        eligible = _make_run("discovery-new", workflow="auto_discovery")
        ContentFactoryRun.objects.filter(pk=eligible.pk).update(slack_user_id="U_DISCOVERY",
            run_request={"domain": "example.com", "requested_topic_count": 2, "client_request_id": "original-dispatch"})
        eligible.refresh_from_db()
        identity = (eligible.domain, eligible.github_repo, eligible.slack_user_id, eligible.organization_id, eligible.run_request)
        ContentFactoryRun.objects.filter(pk=historical.pk).update(created_at=since - timedelta(seconds=1))
        ContentFactoryRun.objects.filter(pk=eligible.pk).update(created_at=since)
        before = ContentFactoryRun.objects.filter(pk=historical.pk).values().get()
        response = _FakeResponse(200, {"run_id": eligible.run_id, "workflow": "auto_discovery",
                                       "status": "awaiting_confirmation", "step_states": {}})
        with override_settings(CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE=since.isoformat()), \
                patch("content_factory.reconciliation.requests.get", return_value=response) as get:
            summary = run_content_factory_reconciliation_sweep()
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["adopted"], 1)
        get.assert_called_once()
        self.assertIn(eligible.run_id, get.call_args.args[0])
        self.assertEqual(ContentFactoryRun.objects.filter(pk=historical.pk).values().get(), before)
        eligible.refresh_from_db()
        self.assertEqual(eligible.status, "awaiting_confirmation")
        self.assertEqual((eligible.domain, eligible.github_repo, eligible.slack_user_id, eligible.organization_id, eligible.run_request), identity)

    def test_discovery_adoption_rejects_foreign_identity_and_preserves_current_owner_stop(self):
        from content_factory.reconciliation import _adopt_remote_payload
        run = _make_run("discovery-scope", workflow="auto_discovery")
        before = ContentFactoryRun.objects.filter(pk=run.pk).values().get()
        for changes in ({"run_id": "foreign"}, {"workflow": "direct_generate"}, {"domain": "foreign.test"},
                        {"run_request": {"domain": "foreign.test"}}, {"slack_user_id": "foreign"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                _adopt_remote_payload(run, {"status": "completed", **changes})
        self.assertEqual(ContentFactoryRun.objects.filter(pk=run.pk).values().get(), before)
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="cancelled")
        self.assertEqual(_adopt_remote_payload(run, {"status": "completed"}), "cancelled")
        run.refresh_from_db()
        self.assertEqual(run.status, "cancelled")

    def test_discovery_worker_recovery_stays_with_cf_orphan_sweeper(self):
        now = timezone.now()
        run = _make_run("discovery-stale-heartbeat", workflow="auto_discovery")
        response = _FakeResponse(200, {"run_id": run.run_id, "workflow": "auto_discovery", "status": "running",
                                      "last_progress_at": (now - timedelta(hours=3)).isoformat()})
        with override_settings(CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE=(now - timedelta(days=1)).isoformat()), \
                patch("content_factory.reconciliation.requests.get", return_value=response), \
                patch("content_factory.reconciliation.requests.post", side_effect=AssertionError("Unexpected worker control")):
            summary = run_content_factory_reconciliation_sweep(now=now)
        self.assertEqual(summary["remote_active"], 1)
        self.assertEqual(summary["recovery_requested"], 0)
        run.refresh_from_db()
        self.assertEqual(run.status, "running")
        self.assertNotIn("reconciliation_recovery", run.result)

    def test_discovery_preview_is_bounded_and_never_runs_provider_or_mutating_sweep(self):
        since = timezone.now() - timedelta(days=1)
        for index in range(3):
            _make_run(f"discovery-preview-{index}", workflow="auto_discovery")
        _make_run("discovery-awaiting", workflow="auto_discovery", status="awaiting_confirmation")
        _make_run("discovery-fresh", workflow="auto_discovery", age_minutes=1)
        _make_run("other-workflow", workflow="direct_generate")
        recent_probe = _make_run("discovery-recent-probe", workflow="auto_discovery")
        ContentFactoryRun.objects.filter(pk=recent_probe.pk).update(reconciled_at=timezone.now())
        history = _make_run("discovery-old", workflow="auto_discovery")
        ContentFactoryRun.objects.filter(pk=history.pk).update(created_at=since - timedelta(seconds=1))
        before = list(ContentFactoryRun.objects.order_by("pk").values())
        with patch("content_factory.reconciliation.run_content_factory_reconciliation_sweep", side_effect=AssertionError("Mutation")), \
                patch("requests.sessions.Session.request", side_effect=AssertionError("Network")):
            result = preview_discovery_reconciliation(created_since=since.isoformat(), limit=2)
            out = StringIO()
            call_command("preview_discovery_reconciliation", "--created-since", since.isoformat(), "--limit", "2", stdout=out)
        self.assertEqual(json.loads(out.getvalue()), result)
        self.assertEqual(result["eligible"], 3)
        self.assertEqual(result["selected"], 2)
        self.assertEqual(result["selected_by_status"], {"running": 2})
        self.assertEqual(result["remote_actions"], "not_probed")
        self.assertEqual(list(ContentFactoryRun.objects.order_by("pk").values()), before)
        self.assertNotIn("example.com", out.getvalue())
        self.assertNotIn("discovery-preview-", out.getvalue())

    def test_discovery_preview_rejects_unbounded_or_naive_scope(self):
        for boundary, limit in (("2026-11-02", 10), ("bad", 10), ("2026-11-02T00:00:00Z", 0),
                                ("2026-11-02T00:00:00Z", 101)):
            with self.subTest(boundary=boundary, limit=limit), self.assertNumQueries(0), self.assertRaises(CommandError):
                call_command("preview_discovery_reconciliation", "--created-since", boundary, "--limit", str(limit))

    def test_network_error_leaves_run_untouched_but_stamped(self):
        _make_run("real-run-4", workflow="direct_generate")

        with patch(
            "content_factory.reconciliation.requests.get",
            side_effect=requests.ConnectionError("boom"),
        ):
            summary = run_content_factory_reconciliation_sweep()

        self.assertEqual(summary["errors"], 1)
        run = ContentFactoryRun.objects.get(run_id="real-run-4")
        self.assertEqual(run.status, ContentFactoryRunStatus.RUNNING)
        self.assertIsNotNone(run.reconciled_at)

    def test_non_2xx_probe_leaves_run_untouched(self):
        _make_run("real-run-5", workflow="direct_generate")

        with patch(
            "content_factory.reconciliation.requests.get",
            return_value=_FakeResponse(503, {"detail": "maintenance"}),
        ):
            summary = run_content_factory_reconciliation_sweep()

        self.assertEqual(summary["errors"], 1)
        run = ContentFactoryRun.objects.get(run_id="real-run-5")
        self.assertEqual(run.status, ContentFactoryRunStatus.RUNNING)

    def test_finalize_loses_race_against_fresh_callback(self):
        # A callback may complete the run between candidate selection and
        # the failure write; the guarded finalize must yield.
        run = _make_run("real-run-6", workflow="direct_generate")
        ContentFactoryRun.objects.filter(pk=run.pk).update(
            status=ContentFactoryRunStatus.COMPLETED
        )

        changed = _finalize_run_failure(
            "real-run-6",
            error="should not apply",
            outcome="missing_on_remote",
            now=timezone.now(),
        )

        self.assertFalse(changed)
        run.refresh_from_db()
        self.assertEqual(run.status, ContentFactoryRunStatus.COMPLETED)
        self.assertEqual(run.error, "")

    def test_batch_limit_bounds_probes_per_tick(self):
        for index in range(4):
            _make_run(f"real-run-batch-{index}", workflow="direct_generate")
        remote = {"workflow": "direct_generate", "status": "processing",
                  "activity_heartbeat_at": timezone.now().isoformat()}

        with override_settings(
            CONTENT_FACTORY_URL="http://cf.test",
            CONTENT_FACTORY_RECONCILIATION_BATCH_LIMIT=2,
        ):
            with patch(
                "content_factory.reconciliation.requests.get",
                return_value=_FakeResponse(200, remote),
            ) as mock_get:
                summary = run_content_factory_reconciliation_sweep()

        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(summary["checked"], 2)


class ReconciliationUnconfiguredTests(TestCase):
    @override_settings(CONTENT_FACTORY_URL="", IS_LOCAL_ENV=False)
    def test_placeholders_still_fail_without_remote_config(self):
        _make_run("vibe-marketing-repo_scan-def456", status=ContentFactoryRunStatus.QUEUED)
        _make_run("real-run-7", workflow="direct_generate")

        with patch("content_factory.reconciliation.requests.get") as mock_get:
            summary = run_content_factory_reconciliation_sweep()

        mock_get.assert_not_called()
        self.assertEqual(summary["failed_placeholder"], 1)
        self.assertEqual(summary["errors"], 1)
        placeholder = ContentFactoryRun.objects.get(run_id="vibe-marketing-repo_scan-def456")
        self.assertEqual(placeholder.status, ContentFactoryRunStatus.FAILED)
        real = ContentFactoryRun.objects.get(run_id="real-run-7")
        self.assertEqual(real.status, ContentFactoryRunStatus.RUNNING)
