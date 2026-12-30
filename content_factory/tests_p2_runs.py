"""A start that got lost on its way, what a report may not change, and a profile that is saved twice."""
from django.db import connections
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from core.models import User
from founder_tools.views import FounderToolsProfileView
from workflow_runs.models import ContentFactoryRun
from . import dispatch_outbox, service_views
from .dispatch_models import ContentFactoryDispatchOutbox
from .portable_drafts import PORTABLE_CONSENT
from .self_heal_testing import make_p2_org, fake_member_context, missing_provider


class DispatchAndSnapshotTests(TestCase):
    def setUp(self):
        self.built = make_p2_org()

    def test_new_stamp_does_not_conflict_with_pre_release_reservation_digest(self):
        payload = {"domain": self.built.organization.domain, "client_request_id": "same", "topic": "Example"}
        with transaction.atomic():
            first = dispatch_outbox.reserve_dispatch(organization=self.built.organization, payload=payload)
        old = deepcopy(first.payload)
        old["request"].pop("self_heal_policy_v1")
        first.payload = old
        first.save(update_fields=["payload"])
        with transaction.atomic():
            second = dispatch_outbox.reserve_dispatch(organization=self.built.organization, payload=dict(payload))
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(ContentFactoryDispatchOutbox.objects.count(), 1)

    def test_snapshots_cannot_create_or_replace_backend_owned_keys(self):
        from .p2_foundation import P2_BACKEND_REQUEST_KEYS, P2_BACKEND_RESULT_KEYS
        for keys, merge in ((P2_BACKEND_RESULT_KEYS, service_views._merge_django_owned_run_result),
                            (P2_BACKEND_REQUEST_KEYS, service_views._merge_django_owned_run_request)):
            saved = {key: {"owner": "backend"} for key in keys}
            for incoming in ({}, {key: {"owner": "forged"} for key in keys}):
                self.assertEqual(merge(saved, incoming), saved)
            self.assertEqual(merge({}, saved), {})

    @override_settings(ARTICLES_DISPATCH_RELIABILITY_ENABLED=True)
    def test_conflict_attach_needs_same_org_and_owner_or_member(self):
        org = self.built.organization
        member = User.objects.create_user(email="member@example.test")
        run = ContentFactoryRun.objects.create(run_id="active", organization=org, domain=org.domain,
            status="running", workflow="article_generation", run_request={"roo_points_requested_by_user_id": self.built.owner.pk})
        with missing_provider("founder_tools.startup_team"):
            self.assertEqual(service_views._attach_p2_editorial_conflict(run, {"domain": org.domain}, ack=True).status_code, 200)
            self.assertIsNone(service_views._attach_p2_editorial_conflict(run, {"domain": "foreign.test"}, ack=True))
            run.run_request["roo_points_requested_by_user_id"] = member.pk
            self.assertIsNone(service_views._attach_p2_editorial_conflict(run, {"domain": org.domain}, ack=True))
        with fake_member_context(members={member.pk}, owner_ids={self.built.owner.pk}):
            self.assertEqual(service_views._attach_p2_editorial_conflict(run, {"domain": org.domain}, ack=True).status_code, 200)

    @override_settings(ARTICLES_NO_GENERIC_STOP_ENABLED=True)
    def test_staff_hear_once_about_a_run_that_stopped_without_a_reason(self):
        from .models import OrganizationContentConfig
        org = self.built.organization
        run = ContentFactoryRun.objects.create(run_id="no-reason", organization=org, domain=org.domain, workflow="article_generation",
            status="running", run_request={**PORTABLE_CONSENT, "saved_article": True, "client_request_id": "no-reason"})
        data = {"workflow": run.workflow, "domain": org.domain, "status": "failed", "run_request": {},
                "result": {"error_code": "TERMINAL_CODE_MISSING"}}
        for _ in range(2):
            run, _ = service_views._sync_content_factory_run_snapshot(run_id=run.run_id, data=deepcopy(data), step_states={})
        self.assertEqual((run.status, run.result["error_code"]), ("failed", "TERMINAL_CODE_MISSING"))
        config = OrganizationContentConfig.objects.get(organization=org)
        rows = list(config.pillar_strategy["ops_alerts"].values())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["alert_reason"], "codeless_terminal")

    @override_settings(ARTICLES_DISPATCH_RELIABILITY_ENABLED=True)
    def test_lost_post_adopts_started_run_with_same_key_within_two_minutes(self):
        from . import vibe_marketing_views as views
        org, user = self.built.organization, self.built.owner
        payload = {"client_request_id": "lost-post", "domain": org.domain, "github_repo": "",
                   "roo_points_requested_by_user_id": user.pk, "saved_article": True, **PORTABLE_CONSENT}
        with transaction.atomic():
            row = dispatch_outbox.reserve_dispatch(organization=org, payload=payload)
        now = row.next_attempt_at
        def create(**kwargs):
            return ContentFactoryRun.objects.create(run_id="cf-already-started", domain=org.domain,
                organization=org, workflow="article_generation", status="running", run_request=payload)
        with patch.object(views, "_content_factory_remote_config", return_value={"enabled": True, "base_url": "https://worker.invalid"}), \
                patch.object(views, "_lookup_content_factory_dispatch_by_key", side_effect=[("unknown", {}),
                    ("started", {"run_id": "cf-already-started"})]), \
                patch.object(views, "_content_factory_headers", return_value={}), \
                patch.object(views, "_refresh_article_editorial_payload", return_value=None), \
                patch("integrations.services.article_generation.require_article_activation"), \
                patch("integrations.http_client.post", side_effect=TimeoutError("lost response")) as post, \
                patch.object(views, "_create_local_run", side_effect=create), \
                patch("content_factory.dispatch_binding.bind_dispatch_token_run"):
            dispatch_outbox.process_dispatch_outbox(now=now)
            row.refresh_from_db()
            self.assertLessEqual(row.next_attempt_at-now, timedelta(seconds=120))
            dispatch_outbox.process_dispatch_outbox(now=row.next_attempt_at)
        row.refresh_from_db()
        self.assertEqual(row.state, "delivered")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(ContentFactoryRun.objects.filter(run_id="cf-already-started").count(), 1)


class ProfileIdempotencyTests(TestCase):
    @override_settings(MY_STARTUP_IDEMPOTENT_PROFILE_SAVE_ENABLED=True)
    def test_duplicate_profile_saves_apply_once_and_conflicting_body_is_refused(self):
        built = make_p2_org()
        factory = APIRequestFactory()
        view = FounderToolsProfileView.as_view()
        def save(body):
            request = factory.post("/profile/", body, format="json", HTTP_IDEMPOTENCY_KEY="profile-"+str(built.owner.pk))
            force_authenticate(request, built.owner)
            return view(request)
        first = save({})
        second = save({})
        third = save({"organization_name": "Changed"})
        self.assertEqual((first.status_code, second.status_code, third.status_code), (200, 200, 409))
        self.assertEqual(second["Idempotent-Replayed"], "true")


class ConcurrencyTests(TransactionTestCase):
    """PostgreSQL proves row locking and actual duplicate request exclusion."""
    @override_settings(MY_STARTUP_IDEMPOTENT_PROFILE_SAVE_ENABLED=True)
    def test_concurrent_profile_save_has_one_writer(self):
        from django.db import connection, close_old_connections
        if connection.vendor != "postgresql":
            self.skipTest("Requires disposable PostgreSQL")
        from threading import Event, Thread
        built = make_p2_org()
        entered, release, responses, failures = Event(), Event(), [], []
        original = FounderToolsProfileView._save_profile
        def slow_save(view, request):
            entered.set()
            if not release.wait(timeout=10):
                raise RuntimeError("Timed out waiting for duplicate request")
            return original(view, request)
        def save():
            close_old_connections()
            try:
                user = User.objects.get(pk=built.owner.pk)
                request = APIRequestFactory().post("/profile/", {}, format="json", HTTP_IDEMPOTENCY_KEY="thread-profile")
                force_authenticate(request, user)
                response = FounderToolsProfileView.as_view()(request)
                responses.append(response.status_code)
            except Exception as exc:
                failures.append(repr(exc))
            finally:
                connections.close_all()
        with patch.object(FounderToolsProfileView, "_save_profile", slow_save):
            first = Thread(target=save)
            first.start()
            self.assertTrue(entered.wait(timeout=10))
            duplicate = Thread(target=save)
            duplicate.start()
            duplicate.join(timeout=10)
            self.assertFalse(duplicate.is_alive())
            release.set()
            first.join(timeout=10)
        self.assertEqual(failures, [])
        self.assertEqual(sorted(responses), [200, 409])
