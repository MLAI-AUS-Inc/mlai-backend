"""Database-backed review of the founder preview reply and retained assets."""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from . import website_setup_preview as visual
from . import website_setup_preview_views as views
from .tests_website_connections import WebsiteDatabaseFixture
from .tests_website_setup_preview_unit import HEAD, SOURCE, preview


@override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True,
                   CACHES={**settings.CACHES, "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class WebsiteSetupPreviewDeliveryTests(WebsiteDatabaseFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.run = ContentFactoryRun.objects.create(
            run_id="owned-setup-preview", workflow="article_system_setup", organization=self.org,
            domain=self.org.domain, github_repo=self.website.github_repo, status="awaiting_approval",
            approval_state="approval_required", run_request={**self.binding, "expected_source_sha": SOURCE},
            result={"source_sha": SOURCE, "branch_commit_sha": HEAD},
        )
        self.body = views.PNG_SIGNATURE + b"\0\0\0\rIHDR\0\0\0\x20\0\0\0\x30" + b"\0" * 9
        scope = {key: self.binding[key] for key in visual.SCOPED_FIELDS if key != "run_id"}
        self.record = preview(run_id=self.run.run_id, **scope)
        self.asset = self.record["directory"]["desktop"]
        self.asset["sha256"] = sha256(self.body).hexdigest()
        self.context = SimpleNamespace(organization=self.org)
        self.user = SimpleNamespace(pk=42, is_authenticated=True)
        self.factory = APIRequestFactory()

    def test_authorized_recovery_writes_preview_only_and_both_api_aliases_serve_still(self):
        payload = {"run_id": self.run.run_id, "generation": 2, "state_version": 9, visual.KEY: self.record}
        result = views._save_recovery(self.run, self.org, payload)
        self.assertEqual(result["revision"], self.record["revision"])
        self.run.refresh_from_db()
        self.assertEqual((self.run.status, self.run.approval_state), ("awaiting_approval", "approval_required"))
        self.assertEqual(self.run.result["branch_commit_sha"], HEAD)
        self.assertNotIn(visual.APPROVED, self.run.result)
        other = Organization.objects.create(domain="other-preview.example.test", name="Other preview tenant")
        with (patch("content_factory.vibe_marketing_views._resolve_context_or_response",
                    return_value=(self.context, None)) as context,
              patch("content_factory.vibe_marketing_views._content_factory_remote_config",
                    return_value={"base_url": "https://fixture.test", "enabled": True}),
              patch.object(views.http_client, "get") as remote):
            response = MagicMock(status_code=200, headers={"Content-Type": "image/png"})
            response.iter_content.side_effect = lambda **_: iter([self.body])
            remote.return_value.__enter__.return_value = response
            for prefix in ("/api/v1/vibe-marketing", "/api/v1/my-startup/vibe-marketing"):
                path = f"{prefix}/runs/{self.run.run_id}/setup-preview/{self.record['revision']}/{self.asset['artifact_id']}"
                endpoint = resolve(path)
                request = self.factory.get(path)
                force_authenticate(request, user=self.user)
                self.assertEqual(endpoint.func(request, **endpoint.kwargs).content, self.body)
            context.return_value = (SimpleNamespace(organization=other), None)
            self.assertEqual(endpoint.func(request, **endpoint.kwargs).status_code, 404)
            context.return_value = (self.context, None)
            self.website.generation += 1
            self.website.save(update_fields=["generation"])
            self.assertEqual(endpoint.func(request, **endpoint.kwargs).status_code, 404)
            self.assertEqual(remote.call_count, 2)

    def test_owned_callback_retains_visual_only_for_current_ticket(self):
        from .run_ownership import OWNER_EXECUTION_KEY, OWNER_RESULT_KEY

        ticket = {"execution_id": "current", "generation": 2, "scope": {}}
        self.run.result.update({OWNER_RESULT_KEY: {"schema_version": 1, "identity": {"dispatch_key": "fixture"},
            "authority": {"event_protocol": 1}}, OWNER_EXECUTION_KEY: {"current_execution_id": "current",
            "tickets": {"current": ticket}}})
        self.run.save(update_fields=["result"])
        setup = {"status": "preview_ready", "branch_commit_sha": HEAD, "source_sha": SOURCE}
        envelope = {"body": {"state_projection": {"generation": 2, "state_version": 9,
            "status": "awaiting_approval", "approval_state": "approval_required",
            "result": {**setup, visual.KEY: self.record, "article_system_setup": setup}}}}
        visual.retain_owned_preview(self.run, envelope, {**ticket, "generation": 1})
        self.run.refresh_from_db()
        self.assertNotIn(visual.KEY, self.run.result)
        visual.retain_owned_preview(self.run, envelope, ticket)
        self.run.refresh_from_db()
        self.assertEqual(visual.founder_preview(self.run, self.org)["revision"], self.record["revision"])
        self.assertEqual((self.run.status, self.run.approval_state), ("awaiting_approval", "approval_required"))
        self.assertNotIn(visual.APPROVED, self.run.result)

    def test_legacy_rendered_capture_can_be_reviewed_with_no_interactive_host(self):
        from .service_views import _sync_article_system_setup_callback_to_run

        setup = {"status": "preview_ready", "branch_commit_sha": HEAD, "source_sha": SOURCE}
        data = {**self.binding, **setup, "run_id": self.run.run_id, "generation": 2, "state_version": 9,
            "article_system_setup": setup, visual.KEY: self.record}
        _sync_article_system_setup_callback_to_run(data=data, event_type="article_system_setup_preview_ready")
        self.run.refresh_from_db()
        self.assertEqual((self.run.status, self.run.approval_state), ("awaiting_approval", "approval_required"))
        self.assertEqual(self.run.result["status"], "preview_ready")
        self.assertTrue(visual.founder_preview(self.run, self.org)["approval_eligible"])
