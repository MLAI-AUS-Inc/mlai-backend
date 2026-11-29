"""Review revisions, retained captures, and setup mutation gates."""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from django.test import SimpleTestCase, override_settings

from . import website_setup_preview as visual
from . import website_setup_preview_views as views
from .website_contract import WebsiteAuthorityError


SOURCE, HEAD = "2" * 40, "3" * 40
SCOPE = {"run_id": "run-preview", "website_connection_id": "5ea577d4-0810-4655-971d-d7525f3dce7f",
         "connection_generation": 2, "repository_id": 55, "github_repo": "fixture/website"}


def preview(*, kind="exact", revision="a" * 64, **changes):
    return {"version": 1, "sample_content_version": 1, "kind": kind, "revision": revision, **SCOPE, "source_sha": SOURCE,
            "candidate_sha": HEAD if kind == "exact" else None, "integration_verified": kind == "exact",
            "directory": {"route": "/articles", "desktop": {"artifact_id": "1" * 64, "sha256": "a" * 64},
                          "mobile": {"artifact_id": "2" * 64, "sha256": "b" * 64}},
            "example": {"route": "/articles/a", "desktop": {"artifact_id": "3" * 64, "sha256": "c" * 64},
                        "mobile": {"artifact_id": "4" * 64, "sha256": "d" * 64}}, **changes}


def run_data(record):
    return SimpleNamespace(run_id=SCOPE["run_id"], organization_id=3, workflow="article_system_setup",
        approval_state="approval_required", status="awaiting_approval", domain="example.test",
        result={visual.KEY: record, "setup_ladder": {"head_sha": HEAD}, "source_sha": SOURCE},
        run_request={**SCOPE, "expected_source_sha": SOURCE, "branch": "main", "app_root": ""})


class PreviewMetadataTests(SimpleTestCase):
    def test_schema_filters_unexpected_payload_and_invalid_refs(self):
        value = preview(interactive_url="https://preview.example.test/articles", access_token="unsafe")
        self.assertNotIn("access_token", visual.normalize(value))
        self.assertIn("interactive_url", visual.normalize(value))
        self.assertNotIn("interactive_url", visual.normalize(preview(interactive_url="https://user:pass@localhost")))
        for value in (preview(kind="design", integration_verified=True), preview(kind=[]),
                      preview(example={"route": "/../secret"}), preview(source_sha="short"),
                      preview(kind="exact", candidate_sha=None), preview(sample_content_version=2)):
            self.assertEqual(visual.normalize(value), {})
        value = preview()
        value["example"]["desktop"]["artifact_id"] = value["directory"]["desktop"]["artifact_id"]
        self.assertEqual(visual.normalize(value), {})

    def test_unseeded_directory_reuses_route_with_two_distinct_assets(self):
        unseeded = {"route": "/articles", "desktop": {"artifact_id": "5" * 64, "sha256": "e" * 64},
                    "mobile": {"artifact_id": "6" * 64, "sha256": "f" * 64}}
        record = visual.normalize(preview(existing_directory=unseeded))
        self.assertEqual(record["existing_directory"], unseeded)
        self.assertEqual(visual.artifact_for(record, record["revision"], "6" * 64), unseeded["mobile"])
        self.assertEqual(visual.normalize(preview(existing_directory={**unseeded, "route": "/different"})), {})
        self.assertEqual(visual.normalize(preview(kind="design", existing_directory=unseeded)), {})

    def test_sparse_older_partial_and_foreign_snapshots_cannot_erase_saved_capture(self):
        accepted = preview()
        stored = visual.merge_preview({}, {visual.KEY: accepted, "generation": 2, "state_version": 9})
        for unexpected in ({}, {visual.KEY: {}},
                           {visual.KEY: preview(revision="b" * 64), "generation": 2, "state_version": 8},
                           {visual.KEY: preview(revision="b" * 64, repository_id=123), "generation": 2, "state_version": 12},
                           {visual.KEY: preview(kind="design", revision="b" * 64), "generation": 2, "state_version": 12}):
            self.assertEqual(visual.merge_preview(stored, unexpected)[visual.KEY], accepted)

    def test_newer_verified_revision_replaces_design_as_one_record(self):
        design = preview(kind="design", revision="d" * 64)
        original = visual.merge_preview({}, {visual.KEY: design, "generation": 2, "state_version": 5})
        exact = preview()
        merged = visual.merge_preview(original, {"article_system_setup": {visual.KEY: exact}, "generation": 2, "state_version": 6})
        self.assertEqual(merged[visual.KEY], exact)
        self.assertNotIn(visual.KEY, merged["article_system_setup"])
        conflicting = visual.merge_preview(merged, {visual.KEY: exact, "article_system_setup": {visual.KEY: design}})
        self.assertEqual(conflicting[visual.KEY], exact)

    def test_nested_worker_result_with_outer_version_replaces_previous_design(self):
        from .service_views import _merge_django_owned_run_result

        design = preview(kind="design", revision="d" * 64)
        saved = visual.merge_preview({}, {visual.KEY: design, "generation": 2, "state_version": 5})
        incoming = {"article_system_setup": {visual.KEY: preview()}}
        base = _merge_django_owned_run_result(saved, incoming)
        self.assertEqual(base[visual.KEY], design)
        exact = visual.merge_snapshot_preview(saved, base, envelope={"generation": 2, "state_version": 6}, incoming_result=incoming)
        self.assertEqual(exact[visual.KEY], preview())
        self.assertEqual(exact[visual.STAMP], {"generation": 2, "state_version": 6})


@override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True)
class SetupApprovalTests(SimpleTestCase):
    def setUp(self):
        self.run = run_data(preview())
        self.organization = SimpleNamespace(pk=3, domain="example.test")
        self.site = SimpleNamespace(verified_sha=SOURCE)
        self.enterContext(patch.object(visual, "bound_site", return_value=(self.site, self.run.run_request)))
        self.observed = self.enterContext(patch("content_factory.website_connections.observed_source_sha", return_value=SOURCE))

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS=" example.test, mlai.au ")
    def test_preview_enforcement_stays_within_the_enrolled_sites(self):
        self.assertTrue(visual.required(self.run))
        self.run.domain = "mlai.au"
        self.assertTrue(visual.required(self.run))
        self.run.domain = "www.mlai.au"
        self.assertFalse(visual.required(self.run))
        self.run.domain = ""
        self.assertFalse(visual.required(self.run))

    def test_current_exact_revision_can_approve_and_sticky_receipt_can_merge(self):
        revision = self.run.result[visual.KEY]["revision"]
        self.assertEqual(visual.require_reviewed_revision(self.run, self.organization, revision)["candidate_sha"], HEAD)
        self.assertFalse(visual.merge_allowed(self.run))
        self.run.result[visual.APPROVED] = revision
        self.assertTrue(visual.merge_allowed(self.run))
        with self.assertRaises(WebsiteAuthorityError):
            visual.require_reviewed_revision(self.run, self.organization, "b" * 64)
        self.observed.return_value = "6" * 40
        with self.assertRaises(WebsiteAuthorityError):
            visual.require_reviewed_revision(self.run, self.organization, revision)

    def test_design_is_visible_but_approval_action_refuses_before_effects(self):
        self.run.result[visual.KEY] = preview(kind="design")
        self.assertFalse(visual.founder_preview(self.run, self.organization)["approval_eligible"])
        from .vibe_marketing_views import control_article_run
        with (patch("founder_tools.services.user_may_use_organization", return_value=True),
              patch("content_factory.vibe_marketing_views._call_content_factory_run_action") as remote,
              patch("content_factory.website_setup_owner_approval.on_owner_setup_approve") as owner):
            response = control_article_run(user=Mock(), context=SimpleNamespace(organization=self.organization),
                                           run=self.run, action="approve", data={"setup_preview_revision": "a" * 64})
            self.assertEqual(response.status_code, 409)
            remote.assert_not_called()
            owner.assert_not_called()

    def test_live_source_change_refuses_exact_approval_before_effects(self):
        from .vibe_marketing_views import control_article_run

        with (patch("founder_tools.services.user_may_use_organization", return_value=True),
              patch("content_factory.website_connections.verify_repository_head",
                    side_effect=WebsiteAuthorityError("website_source_changed", "Source changed.")) as verify,
              patch("content_factory.vibe_marketing_views._call_content_factory_run_action") as remote,
              patch("content_factory.website_setup_owner_approval.on_owner_setup_approve") as owner):
            response = control_article_run(user=Mock(), context=SimpleNamespace(organization=self.organization),
                run=self.run, action="approve", data={"setup_preview_revision": self.run.result[visual.KEY]["revision"]})
        self.assertEqual(response.status_code, 409)
        verify.assert_called_once_with(self.site, SOURCE)
        remote.assert_not_called()
        owner.assert_not_called()

    def test_model_led_capture_requires_existing_independent_candidate_proof(self):
        from .website_model_led_setup import TIER

        self.run.result["setup_ladder"]["tier"] = TIER
        revision = self.run.result[visual.KEY]["revision"]
        with patch("content_factory.website_model_led_setup.reviewed_base", return_value="") as proof:
            self.assertFalse(visual.founder_preview(self.run, self.organization)["approval_eligible"])
            with self.assertRaises(WebsiteAuthorityError):
                visual.require_reviewed_revision(self.run, self.organization, revision)
            proof.return_value = SOURCE
            self.assertTrue(visual.founder_preview(self.run, self.organization)["approval_eligible"])

    def test_replaced_candidate_or_foreign_binding_cannot_project(self):
        self.run.result["setup_ladder"]["head_sha"] = "6" * 40
        self.assertIsNone(visual.founder_preview(self.run, self.organization))
        self.run.result["setup_ladder"]["head_sha"] = HEAD
        self.run.result[visual.KEY]["connection_generation"] += 1
        self.assertIsNone(visual.founder_preview(self.run, self.organization))
        self.assertTrue(visual.projection(self.run, SimpleNamespace(organization=self.organization))["setupPreviewRequired"])

    def test_automatic_path_holds_missing_and_offers_visible_design_without_posting_approval(self):
        from .website_prepare import _setup_owner_action, approve_prepared_setup
        context = SimpleNamespace(organization=self.organization)
        config = SimpleNamespace(website_connection=self.site)
        self.run.result.pop(visual.KEY)
        self.assertEqual(approve_prepared_setup(self.run, context, config, user=Mock()), {"status": "pending"})
        self.run.result[visual.KEY] = preview(kind="design")
        response = approve_prepared_setup(self.run, context, config, user=Mock())
        self.assertEqual(response["user_action"]["id"], "review_setup")
        self.site.organization = self.organization
        action = _setup_owner_action(self.run, {"status": "design_preview_ready"}, self.site)
        self.assertEqual(action, {"id": "review_setup", "label": "Review setup preview",
                                  "run_id": self.run.run_id, "integration_pending": True})

    def test_scaffold_worker_checks_same_visual_revision_before_merge(self):
        from .publish_merge_worker import _consent

        receipt = {"kind": "scaffold", "head_sha": HEAD, "pr_url": "https://example.test/pull/1"}
        self.run.workflow = "scaffold_articles"
        self.run.organization = self.organization
        approval = {"version": 1, **receipt, "approved_at": "stamp", "approved_by_user_id": 17}
        self.run.result["owner_merge_approval_v1"] = approval
        with patch("content_factory.publish_merge_worker._approver", return_value=True):
            self.assertEqual(_consent(self.run, receipt), ("merge_waiting_approval", None))
            approval[visual.APPROVED] = self.run.result[visual.KEY]["revision"]
            self.assertEqual(_consent(self.run, receipt), ("owner_merge_approval_v1", approval))
            self.run.result[visual.KEY] = preview(revision="c" * 64)
            self.assertEqual(_consent(self.run, receipt), ("merge_waiting_approval", None))


class SetupAssetProxyTests(SimpleTestCase):
    def setUp(self):
        self.payload = (views.PNG_SIGNATURE + b"\0\0\0\rIHDR\0\0\0\x20\0\0\0\x30" + b"\0" * 9)
        self.record = preview()
        self.target = self.record["directory"]["desktop"]
        self.target["sha256"] = sha256(self.payload).hexdigest()
        self.run = run_data(self.record)
        self.run.refresh_from_db = Mock()
        self.enterContext(patch.object(views, "_resolve_run",
            return_value=(SimpleNamespace(organization=Mock()), self.run, None)))
        self.visual = self.enterContext(patch.object(visual, "visual_for", return_value=(self.record, Mock())))
        self.enterContext(patch("content_factory.vibe_marketing_views._content_factory_remote_config",
                                return_value={"base_url": "https://fixture.test", "enabled": True}))
        self.remote = self.enterContext(patch.object(views.http_client, "get"))
        response = MagicMock(status_code=200, headers={"Content-Type": "image/png"})
        response.iter_content.return_value = iter([self.payload])
        self.remote.return_value.__enter__.return_value = response
        self.response = response

    def get(self, digest=None, asset=None):
        return views.WebsiteSetupPreviewAssetView().get(
            Mock(), SCOPE["run_id"], digest or self.record["revision"], asset or self.target["artifact_id"])

    def test_hash_checked_png_and_no_outbound_redirect(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.payload)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertFalse(self.remote.call_args.kwargs["allow_redirects"])

    def test_unlisted_asset_or_old_revision_never_contacts_worker(self):
        self.assertEqual(self.get(digest="6" * 64).status_code, 404)
        self.assertEqual(self.get(asset="9" * 64).status_code, 404)
        self.remote.assert_not_called()

    def test_changed_bytes_or_revoked_scope_while_fetching_are_refused(self):
        self.response.iter_content.return_value = iter([self.payload + b"bad"])
        self.assertEqual(self.get().status_code, 502)
        self.response.iter_content.return_value = iter([self.payload])
        self.visual.side_effect = [(self.record, Mock()), ({}, None)]
        self.assertEqual(self.get().status_code, 404)


class SetupRecoveryProxyTests(SimpleTestCase):
    def test_owned_recovery_echoes_only_backend_admission_and_current_ticket(self):
        from .run_ownership import (OWNER_EXECUTION_KEY, OWNER_RESULT_KEY, WIRE_EXECUTION_KEY,
                                    WIRE_REQUEST_KEY)

        run = run_data(preview(kind="design"))
        self.assertEqual(views._recovery_control(run), {})
        run.result[OWNER_RESULT_KEY] = {"schema_version": 1, "identity": {"dispatch_key": "original"},
            "authority": {"event_protocol": 1}}
        self.assertIsNone(views._recovery_control(run))
        ticket = {"generation": 2, "execution_id": "current"}
        run.result[OWNER_EXECUTION_KEY] = {"current_execution_id": "current", "tickets": {"current": ticket}}
        self.assertEqual(views._recovery_control(run), {WIRE_REQUEST_KEY: {"dispatch_key": "original", "event_protocol": 1},
            WIRE_EXECUTION_KEY: ticket})

    def test_queued_response_retains_design_and_does_not_send_approval(self):
        design = preview(kind="design")
        run = run_data(design)
        organization = SimpleNamespace(pk=3, domain="example.test")
        context = SimpleNamespace(organization=organization)
        queued = {"run_id": run.run_id, "state_version": 6, "generation": 2, visual.KEY: design}
        with (patch.object(views, "_resolve_run", return_value=(context, run, None)),
              patch("founder_tools.services.user_may_use_organization", return_value=True),
              patch.object(visual, "bound_site", return_value=(Mock(), run.run_request)),
              patch("content_factory.website_connections.verify_repository_head") as verify,
              patch("content_factory.vibe_marketing_views._content_factory_remote_config",
                    return_value={"base_url": "https://fixture.test", "enabled": True}),
              patch.object(views.http_client, "post", return_value=Mock(status_code=202, json=Mock(return_value=queued))) as post,
              patch.object(views, "_save_recovery", return_value=design) as save):
            response = views.WebsiteSetupPreviewRecoveryView().post(Mock(), run.run_id)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data, {"status": "preparing", "setupPreview": design})
        self.assertEqual(verify.call_args.args[1], SOURCE)
        self.assertTrue(post.call_args.args[0].endswith("/setup-preview/recover"))
        self.assertEqual(post.call_args.kwargs["json"], {})
        save.assert_called_once_with(run, organization, queued)
