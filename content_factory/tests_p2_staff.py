"""Persisted staff access, recovery idempotency, incident dedupe and load gates."""
from django.db import connections
from dataclasses import replace
from datetime import datetime, timedelta, timezone as utc
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from core.models import User
from community_chat.admin_access import admin_sections
from community_chat.models import CommunityChatDevice
from community_chat.staff_console_views import StartupListView, StartupDetailView, StartupActionView, AlertListView, AlertAckView
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun
from .models import OrganizationContentConfig
from . import failure_policy_engine as engine, staff_console as console, staff_alert_rules as rules
from .founder_journey_alerts import queue_founder_journey_alert
from .self_heal_testing import ALL_FLAGS_ON, make_p2_org, make_stamped_run, fake_provider, fake_member_context

KEPT = {"saved_article": True}
RETRY = engine.Decision("retry", None, "backoff", 1, None, "policy")


class RetryAnswerTests(SimpleTestCase):
    """Staff read "Retry accepted" only for a try that this press started."""

    now = datetime(2026, 1, 10, 12, tzinfo=utc.utc)
    accepted = {"mode": "policy", "attempts": 4, "last_action": "resume", "last_action_at": now.isoformat(),
                "pending_action": {"action": "resume", "attempt": 4, "state": "accepted"}}

    def retry(self, receipt):
        decision = engine.Decision("resume", self.now + timedelta(minutes=5), "repair", 4, None, "policy")
        with patch.object(engine, "decide", return_value=decision), \
                patch.object(engine, "apply", return_value=receipt) as apply:
            response = console._perform("retry_now", SimpleNamespace(result={}), None, None, now=self.now)
        self.assertIs(response["receipt"], receipt)
        self.assertEqual(response["status"], "done" if response["retryOutcome"] == "accepted" else "refused")
        self.assertEqual(apply.call_args.args[1].at, self.now)
        return response["retryOutcome"]

    def test_a_try_that_this_press_started_is_accepted(self):
        self.assertEqual(self.retry(self.accepted), "accepted")

    def test_no_dispatch_and_an_explicit_refusal_are_not_success(self):
        for receipt in ({"mode": "observe", "last_action": "resume"}, {"status": "deferred", "reason": "execution_owned"},
                        {"status": "refused"}, {"mode": "policy", "last_action": "none", "pending_action": {"state": "refused"}},
                        *({"mode": "policy", "last_action": action} for action in ("none", "await_owner", "stop", "observe"))):
            with self.subTest(receipt=receipt):
                self.assertEqual(self.retry(receipt), "not_started")

    def test_an_older_acceptance_does_not_answer_a_new_press(self):
        for receipt in ({**self.accepted, "last_action_at": (self.now - timedelta(minutes=1)).isoformat()},
                        {**self.accepted, "pending_action": {"action": "retry", "attempt": 4, "state": "accepted"}},
                        {**self.accepted, "pending_action": {"action": "resume", "attempt": 3, "state": "accepted"}}):
            with self.subTest(receipt=receipt):
                self.assertEqual(self.retry(receipt), "unconfirmed")

    def test_an_uncertain_handoff_does_not_read_as_declined(self):
        for receipt in (None, {}, {"action": "resume"},
                        *({"last_action": "none", "pending_action": {"state": state}}
                          for state in ("reserved", "uncertain", "reconciliation_required"))):
            with self.subTest(receipt=receipt):
                self.assertEqual(self.retry(receipt), "unconfirmed")


@override_settings(**ALL_FLAGS_ON)
class StaffTests(TestCase):
    def setUp(self):
        cache.clear()
        self.built = make_p2_org()
        self.org = self.built.organization
        self.staff = User.objects.create_superuser(email=uuid4().hex+"@staff.example.test")
        self.device = CommunityChatDevice.objects.create(user=self.staff, public_key="a"*64, status="verified")
        self.factory = APIRequestFactory()

    def call(self, view, *, user=None, verified=True, data=None, **kwargs):
        request = self.factory.post("/", data, format="json") if data is not None else self.factory.get("/")
        if user is not False:
            force_authenticate(request, user=user or self.staff)
        if verified:
            request.community_chat_public_key = self.device.public_key
            request.community_chat_installation_id = self.device.installation_id
        return view.as_view()(request, **kwargs)

    def new_run(self, **changes):
        changes["run_request"] = {**KEPT, **changes.get("run_request", {})}
        run = make_stamped_run(self.org, **changes)
        ContentFactoryRun.objects.filter(pk=run.pk).update(domain=self.org.domain)
        run.domain = self.org.domain
        return run

    def action(self, run, action, key=None, **extra):
        return console.perform_action(self.org.pk, {"action": action, "runId": run.run_id,
            "idempotencyKey": key or uuid4().hex, **extra}, by_user=self.staff)

    def test_all_routes_refuse_founder_member_signedout_staff_without_verified_admin(self):
        views = [(StartupListView, {}), (StartupDetailView, {"organization_id": self.org.pk}),
                 (StartupActionView, {"organization_id": self.org.pk}), (AlertListView, {}), (AlertAckView, {"alert_id": "unknown"})]
        for view, args in views:
            for user, verified in ((False, False), (self.built.owner, True), (self.staff, False)):
                with self.subTest(view=view, user=user):
                    response = self.call(view, user=user, verified=verified, data={} if view in (StartupActionView, AlertAckView) else None, **args)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.data["reason"], "not_authorised")
        self.staff.is_staff = False
        self.staff.save(update_fields=["is_staff"])
        self.assertEqual(self.call(StartupListView).status_code, 403)
        with fake_member_context(members=[self.built.owner.pk]):
            self.assertEqual(self.call(StartupListView, user=self.built.owner).status_code, 403)

    def test_section_and_flag_gate(self):
        request = self.factory.get("/")
        request.user = self.staff
        self.assertIn("startups", admin_sections(request))
        request.user = self.built.owner
        self.assertNotIn("startups", admin_sections(request))
        with override_settings(MY_STARTUP_STAFF_CONSOLE_ENABLED=False):
            request.user = self.staff
            self.assertNotIn("startups", admin_sections(request))
            self.assertEqual(self.call(StartupListView).status_code, 403)

    def test_verified_staff_routes_and_detail_never_return_config_secrets(self):
        run = self.new_run(result={"error_code": "NOT_A_CODE", "self_heal_v1": {"attempts": 2}})
        self.built.config.github_token_encrypted = "fixture-secret"
        self.built.config.save(update_fields=["github_token_encrypted"])
        self.assertEqual(self.call(StartupListView).status_code, 200)
        response = self.call(StartupDetailView, organization_id=self.org.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["runId"], run.run_id)
        self.assertEqual(response.data["copyId"], "working")
        self.assertEqual(response.data["owner"]["email"], self.built.owner.email)
        self.assertNotIn("fixture-secret", str(response.data))

    def test_completed_staff_row_keeps_the_closed_founder_copy_vocabulary(self):
        self.new_run(status="completed", result={"draft_ready_v1": {"version": 1}})
        row = console.startup_list({})["results"][0]
        self.assertEqual(row["state"], "done")
        self.assertIsNone(row["copyId"])

    def test_an_older_run_is_no_longer_shown_or_acted_on(self):
        older = make_stamped_run(self.org, result={"error_code": "EDITORIAL_REJECTED"})
        make_stamped_run(self.org, workflow="article_system_setup")
        self.assertIsNone(console.startup_list({})["results"][0]["runId"])
        self.assertEqual(console.startup_detail(self.org.pk)["runs"], [])
        with self.assertRaises(ContentFactoryRun.DoesNotExist):
            self.action(older, "retry_now")

    def test_detail_shows_the_connected_website(self):
        from .website_models import WebsiteConnection
        site = WebsiteConnection.objects.create(organization=self.org, github_repo="synthetic/site", branch="main",
            repository_id=123, site_url="https://site.example.test")
        self.built.config.website_connection = site
        self.built.config.save(update_fields=["website_connection"])
        self.assertEqual(console.startup_detail(self.org.pk)["website"],
                         {"id": str(site.pk), "state": site.state, "repository": "synthetic/site",
                          "siteUrl": "https://site.example.test"})

    def test_every_startup_paginated_with_at_most_six_queries(self):
        Organization.objects.bulk_create([Organization(name=f"Startup {i}", domain=f"staff-{i}.example.test") for i in range(103)])
        with CaptureQueriesContext(connection) as queries:
            page = console.startup_list({})
        self.assertLessEqual(len(queries), 6)
        self.assertEqual(len(page["results"]), 50)
        second = console.startup_list({"cursor": page["next"]})
        third = console.startup_list({"cursor": second["next"]})
        ids = [r["organizationId"] for p in (page, second, third) for r in p["results"]]
        self.assertEqual(len(ids), 104)
        self.assertEqual(len(set(ids)), 104)
        self.assertIsNone(third["next"])

    def test_overdue_list_filter_ack_and_ids_only_details(self):
        run = self.new_run(result={"error_code": "NOT_A_CODE", "last_transitions": [{"at": timezone.now().isoformat(), "from": "working", "to": "your_turn"}]})
        alert_id = queue_founder_journey_alert(organization=self.org, alert_reason="unregistered_failure_code", run=run)
        config = OrganizationContentConfig.objects.get(organization=self.org)
        receipts = config.pillar_strategy["ops_alerts"]
        details = receipts[alert_id]["details"]
        self.assertEqual(details["run_id"], run.run_id)
        self.assertNotIn("@", str(details))
        self.assertNotIn("https://", str(details))
        details["ack_due_at"] = (timezone.now()-timedelta(hours=1)).isoformat()
        config.save(update_fields=["pillar_strategy"])
        page = console.startup_list({"alerts": "overdue"})
        self.assertEqual(page["overdueAlerts"], 1)
        self.assertEqual(page["results"][0]["organizationId"], self.org.pk)
        self.assertEqual(self.call(AlertListView).data["results"][0]["startupName"], self.org.name)
        first = self.call(AlertAckView, data={}, alert_id=alert_id)
        second = self.call(AlertAckView, data={}, alert_id=alert_id)
        self.assertEqual(first.data, second.data)
        self.assertEqual(console.startup_list({"alerts": "overdue"})["results"], [])

    def test_unknown_code_rule_dedupes(self):
        self.new_run(result={"error_code": "NOT_A_CODE"})
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 1)
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 0)

    def test_codeless_rule_and_ingest_share_one_identity(self):
        run = self.new_run(result={"error_code": "TERMINAL_CODE_MISSING"})
        queue_founder_journey_alert(organization=self.org, alert_reason="codeless_terminal", run=run)
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 0)
        config = OrganizationContentConfig.objects.get(organization=self.org)
        self.assertEqual(len(config.pillar_strategy["ops_alerts"]), 1)

    def test_codeless_raw_terminal_fires_once(self):
        self.new_run(result={})
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 1)
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 0)

    def test_a_free_article_that_used_its_budget_up_is_told_once(self):
        run = self.new_run(result={"error_code": "RUN_BUDGET_EXHAUSTED"})
        self.new_run(run_request={"roo_points_billing_status": "charged"}, result={"error_code": "RUN_BUDGET_EXHAUSTED"})
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 2)
        config = OrganizationContentConfig.objects.get(organization=self.org)
        self.assertEqual({(a["alert_reason"], a["run_id"]) for a in config.pillar_strategy["ops_alerts"].values()},
                         {("our_team_item", run.run_id), ("free_budget_exhausted", run.run_id)})
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 0)

    def test_nothing_that_the_older_setup_left_raises_an_alert(self):
        make_stamped_run(self.org, workflow="article_system_setup", result={})
        make_stamped_run(self.org, result={"error_code": "NOT_A_CODE"})
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 0)

    def test_queue_age_rule_fires_once(self):
        run = self.new_run(status="queued")
        ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=timezone.now()-timedelta(minutes=11))
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 1)
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 0)

    def test_provider_rate_rule_global_fires_once_and_ack(self):
        self.new_run(result={"error_code": "REVIEW_PROVIDER_UNAVAILABLE"})
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 1)
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 0)
        receipt = rules.global_alerts()[0]
        self.assertEqual(receipt["alert_reason"], "provider_error_rate")
        self.assertIsNone(receipt["run_id"])
        console.acknowledge_alert(receipt["alert_id"], by_user=self.staff)
        self.assertFalse(rules.open_alert(rules.global_alerts()[0]))

    def test_throttle_spike_fires_once(self):
        from .staff_signals import count
        count("founder_throttled", amount=6)
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 1)
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 0)
        self.assertEqual(rules.global_alerts()[0]["alert_reason"], "throttle_spike")

    def test_refresh_spike_above_seven_day_baseline_fires_once(self):
        from .staff_signals import count
        now = timezone.now()
        count("refresh_failed", now=now-timedelta(days=2), amount=167)
        count("refresh_failed", now=now, amount=4)
        self.assertEqual(rules.run_alert_rule_sweep(now=now)["queued"], 1)
        self.assertEqual(rules.run_alert_rule_sweep(now=now)["queued"], 0)
        self.assertEqual(rules.global_alerts()[0]["alert_reason"], "refresh_failure_spike")

    def test_github_callback_spike_fires_once(self):
        from .staff_signals import count
        count("github_callback_failed", amount=6)
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 1)
        self.assertEqual(rules.run_alert_rule_sweep()["queued"], 0)
        self.assertEqual(rules.global_alerts()[0]["alert_reason"], "github_callback_failures")

    def test_overdue_log_once_per_melbourne_day(self):
        with self.assertLogs(rules.logger, level="WARNING") as logs:
            rules.run_alert_rule_sweep()
        self.assertEqual(sum("staff_alert_overdue" in x for x in logs.output), 1)
        with patch.object(rules.logger, "warning") as log:
            rules.run_alert_rule_sweep()
        log.assert_not_called()

    def test_sweep_never_replays_runs_from_before_the_alert_start_date(self):
        """10 Nov 2026: one tick loaded every terminal run whole and the scheduler was OOM-killed."""
        old = self.new_run(result={})
        ContentFactoryRun.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=30))
        since = (timezone.now() - timedelta(days=1)).date().isoformat()
        with override_settings(ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE=since):
            self.assertEqual(rules.run_alert_rule_sweep()["queued"], 0)
            self.new_run(result={})
            self.assertEqual(rules.run_alert_rule_sweep()["queued"], 1)

    def test_sweep_streams_only_the_columns_the_rules_read(self):
        other = make_p2_org().organization
        first = self.new_run(result={})
        middle = make_stamped_run(other, status="queued", run_request=KEPT)
        last = self.new_run(status="queued")
        stream = rules.iter_staff_alert_runs
        seen = []

        def observe(queryset):
            # Django can render values() ordering as column positions. Verify
            # the actual fields and the row order, including the tie-breaker.
            self.assertEqual(queryset.query.order_by, ("organization_id", "pk"))
            for run in stream(queryset):
                seen.append(run.pk)
                yield run

        with patch.object(rules, "iter_staff_alert_runs", observe), CaptureQueriesContext(connection) as queries:
            rules.run_alert_rule_sweep()
        self.assertEqual(seen, [first.pk, last.pk, middle.pk])
        # The scan projects the request. Incident writes re-read full model instances.
        scans = [q["sql"] for q in queries if 'FROM "content_factory_run"' in q["sql"] and ' AS "run_request"' in q["sql"]]
        self.assertEqual(len(scans), 1, [q["sql"][:200] for q in queries])
        projection = scans[0].split(" FROM ")[0]
        for heavy in ("verification_summary", "acceptance_summary", "step_order", "selection_data"):
            self.assertNotIn(heavy, projection)
        if connection.vendor == "postgresql":
            self.assertIn('."result" - ', projection)
            self.assertIn(' AS "_projected_result"', projection)
            self.assertNotIn('."result" AS "result"', projection)

    def test_rules_off_do_no_queries_or_effects(self):
        with override_settings(ARTICLES_STAFF_ALERT_RULES_ENABLED=False), self.assertNumQueries(0):
            self.assertEqual(rules.run_alert_rule_sweep(), {"status": "disabled"})

    def test_sweep_five_hundred_idle_orgs_under_two_seconds_and_batched_queries(self):
        orgs = Organization.objects.bulk_create([Organization(name="Load", domain=f"load-{i}.test") for i in range(499)])
        OrganizationContentConfig.objects.bulk_create([OrganizationContentConfig(organization=o) for o in orgs])
        start = monotonic()
        with CaptureQueriesContext(connection) as queries:
            result = rules.run_alert_rule_sweep(limit=500)
        self.assertEqual(result["organizations"], 500)
        self.assertLess(monotonic()-start, 2)
        # One of the five is the scalar read of marked test organisations (plan F1).
        self.assertLessEqual(len(queries), 5)

    def test_retry_now_changes_only_backoff_time_not_caps_and_replays(self):
        later = replace(RETRY, at=timezone.now()+timedelta(hours=1))
        with patch.object(engine, "decide", return_value=later), \
                patch.object(engine, "apply", return_value={"action": "retry", "attempts": 1}) as apply:
            run = self.new_run()
            one = self.action(run, "retry_now", key="same")
            two = self.action(run, "retry_now", key="same")
        self.assertEqual(one[:2], two[:2])
        self.assertTrue(two[2])
        apply.assert_called_once()
        self.assertLess(apply.call_args.args[1].at-timezone.now(), timedelta(seconds=1))
        self.assertIsNone(apply.call_args.args[1].cap)
        status, body, _ = console.perform_action(self.org.pk, {"action": "retry_now", "runId": run.run_id, "idempotencyKey": "same", "note": "different"}, by_user=self.staff)
        self.assertEqual(status, 409)

    def test_actions_scope_tenant_bounds_notes_history_and_http_replay(self):
        run = self.new_run(result={"staff_actions_v1": [{"action": "old"}]*25})
        before = ContentFactoryRun.objects.get(pk=run.pk).updated_at
        with patch.object(engine, "decide", return_value=RETRY), patch.object(engine, "apply", return_value={}):
            payload = {"action": "retry_now", "runId": run.run_id, "idempotencyKey": "repeat", "note": "x"*600}
            self.assertEqual(self.call(StartupActionView, data=payload, organization_id=self.org.pk).status_code, 200)
            replay = self.call(StartupActionView, data=payload, organization_id=self.org.pk)
            self.assertEqual(replay["Idempotent-Replayed"], "true")
        run.refresh_from_db()
        self.assertEqual(run.updated_at, before)  # What staff press is no sign of life of the run.
        self.assertEqual(len(run.result["staff_actions_v1"]), 20)
        self.assertEqual(len(run.result["staff_actions_v1"][-1]["note"]), 500)
        other = make_p2_org().organization
        self.assertEqual(self.call(StartupActionView, data=payload, organization_id=other.pk).status_code, 404)

    def test_resolve_acknowledges_and_resolves_then_notifies_once(self):
        run = self.new_run()
        key = queue_founder_journey_alert(organization=self.org, alert_reason="our_team_item", run=run)
        notify = Mock(return_value=1)
        with fake_provider("content_factory.founder_transitions", notify_team_resolved=notify):
            self.action(run, "resolve_and_notify", key="resolve")
            self.action(run, "resolve_and_notify", key="resolve")
        notify.assert_called_once()
        receipt = OrganizationContentConfig.objects.get(organization=self.org).pillar_strategy["ops_alerts"][key]
        self.assertTrue(receipt["acknowledged_at"])
        self.assertTrue(receipt["resolved_at"])


@override_settings(**ALL_FLAGS_ON)
class StaffConcurrencyTests(TransactionTestCase):
    def test_two_staff_requests_with_one_key_apply_once(self):
        if connection.vendor != "postgresql":
            self.skipTest("Real row-lock concurrency requires PostgreSQL.")
        from threading import Event, Thread
        from django.db import close_old_connections
        cache.clear()
        built = make_p2_org()
        staff = User.objects.create_superuser(email="concurrent-staff@example.test")
        run = make_stamped_run(built.organization, run_request=KEPT)
        entered, release = Event(), Event()
        calls, outcomes, errors = [], [], []
        def apply(*args, **kwargs):
            calls.append(1)
            entered.set()
            release.wait(10)
            return {"action": "retry"}
        data = {"action": "retry_now", "runId": run.run_id, "idempotencyKey": "same-key"}
        def invoke():
            close_old_connections()
            try:
                outcomes.append(console.perform_action(built.organization.pk, data, by_user=staff)[0])
            except BaseException as exc:
                errors.append(exc)
            finally:
                connections.close_all()
        with patch.object(engine, "decide", return_value=RETRY), patch.object(engine, "apply", side_effect=apply):
            first = Thread(target=invoke)
            first.start()
            self.assertTrue(entered.wait(10))
            second = Thread(target=invoke)
            second.start()
            second.join(10)
            release.set()
            first.join(10)
        self.assertFalse(errors)
        self.assertEqual(sorted(outcomes), [200, 409])
        self.assertEqual(calls, [1])
        run.refresh_from_db()
        self.assertEqual(len(run.result["staff_actions_v1"]), 1)


@override_settings(ARTICLES_STAFF_ALERT_RULES_ENABLED=True)
class GithubSignalTests(TestCase):
    def test_early_native_and_later_failures_count_once_success_and_legacy_do_not(self):
        from types import SimpleNamespace
        from .staff_signals import total
        def module(flow):
            return SimpleNamespace(CONNECTED="connected", begin_callback=lambda request: flow)
        cache.clear()
        self.assertIsNone(rules.begin_github_callback(module(None), object()))
        success = SimpleNamespace(response=None, redirect=lambda reason: reason)
        self.assertEqual(rules.begin_github_callback(module(success), object()).redirect("connected"), "connected")
        self.assertEqual(total("github_callback_failed", window=timedelta(hours=1)), 0)
        early = SimpleNamespace(response=object(), redirect=lambda reason: reason)
        rules.begin_github_callback(module(early), object())
        early.redirect("cancelled")
        self.assertEqual(total("github_callback_failed", window=timedelta(hours=1)), 1)
        late = SimpleNamespace(response=None, redirect=lambda reason: reason)
        rules.begin_github_callback(module(late), object())
        late.redirect("no_repo")
        late.redirect("authorization_failed")
        self.assertEqual(total("github_callback_failed", window=timedelta(hours=1)), 2)
