"""Review revisions, retained captures, and setup mutation gates."""

from hashlib import sha256
from datetime import timedelta
from contextlib import nullcontext
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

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


def editor_preview():
    record = preview(revision="e" * 64)
    for index, (page, device) in enumerate(
            [(page, device) for page in ("directory", "example") for device in visual.VIEWPORTS], start=5):
        record[page][device]["review_manifest"] = {"artifact_id": str(index) * 64, "sha256": "f" * 64}
    return record


class PreviewMetadataTests(SimpleTestCase):
    def test_capture_upgrade_cannot_be_downgraded_by_a_sparse_exact_receipt(self):
        old = {visual.KEY: editor_preview(), visual.STAMP: {"generation": 2, "state_version": 3}}
        incoming = {visual.KEY: preview(), "generation": 2, "state_version": 4}
        result = visual.merge_preview(old, incoming)
        self.assertTrue(visual.has_editor_assets(result[visual.KEY]))
        incoming[visual.KEY] = editor_preview()
        incoming[visual.KEY]["directory"]["mobile"]["review_manifest"]["artifact_id"] = "1" * 64
        self.assertEqual(visual.normalize(incoming[visual.KEY]), {})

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

    def test_pictures_taken_online_keep_their_mark_and_nothing_else_can_claim_it(self):
        # Content Factory marks pictures it took from the hosted preview (its decision 2026-12-09a).
        self.assertEqual(visual.normalize(preview(capture="live_preview"))["capture"], "live_preview")
        for unmarked in (preview(), preview(capture="offline"), preview(capture=True),
                         preview(kind="design", capture="live_preview")):
            self.assertNotIn("capture", visual.normalize(unmarked))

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

    def test_design_stays_private_and_approval_action_refuses_before_effects(self):
        self.run.result[visual.KEY] = preview(kind="design")
        self.assertIsNone(visual.founder_preview(self.run, self.organization))
        from .vibe_marketing_views import control_article_run
        with (patch("founder_tools.services.user_may_use_organization", return_value=True),
              patch("content_factory.vibe_marketing_views._call_content_factory_run_action") as remote,
              patch("content_factory.website_setup_owner_approval.on_owner_setup_approve") as owner):
            response = control_article_run(user=Mock(), context=SimpleNamespace(organization=self.organization),
                                           run=self.run, action="approve", data={"setup_preview_revision": "a" * 64})
            self.assertEqual(response.status_code, 409)
            remote.assert_not_called()
            owner.assert_not_called()

    def test_a_drawing_is_recovery_state_only_even_when_run_is_waiting(self):
        from .website_verified_setup_publication import LINEAGE

        self.run.result[visual.KEY] = preview(kind="design")
        context = SimpleNamespace(organization=self.organization)
        self.assertEqual(visual.projection(self.run, context), {"setupPreviewRequired": True})
        self.assertEqual(visual.retained(self.run.result), preview(kind="design"))
        self.assertFalse(visual.merge_allowed(self.run))
        self.run.run_request[LINEAGE] = {"version": 1}
        self.assertIsNone(visual.founder_preview(self.run, self.organization))
        self.run.run_request.pop(LINEAGE)
        self.run.status, self.run.approval_state = "running", "not_required"
        self.assertEqual(visual.projection(self.run, context), {"setupPreviewRequired": True})

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=False)
    def test_changing_rollout_cannot_approve_a_saved_connected_design(self):
        self.run.result[visual.KEY] = preview(kind="design")
        self.assertTrue(visual.required(self.run))
        self.assertFalse(visual.merge_allowed(self.run))
        self.run.run_request = {}
        self.assertFalse(visual.required(self.run))

    def test_real_pictures_of_a_waiting_setup_can_be_approved_and_a_moved_website_asks_for_a_restart(self):
        self.run.result[visual.KEY] = preview(capture="live_preview")
        ready = visual.founder_preview(self.run, self.organization)
        self.assertTrue(ready["approval_eligible"])
        self.assertEqual(ready["capture"], "live_preview")
        self.assertNotIn("approval_blocked_reason", ready)
        self.assertNotIn("approval_restart_required", ready)
        self.observed.return_value = "6" * 40
        moved = visual.founder_preview(self.run, self.organization)
        self.assertEqual(moved["approval_blocked_reason"], visual.SOURCE_CHANGED_BLOCKER)
        self.assertIs(moved["approval_restart_required"], True)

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

    def test_editor_approval_requires_current_draft_and_visual(self):
        preview = editor_preview()
        request = {"reviewed_revision": "current-draft"}
        snapshot = {"revision": "current-draft", "setupPreviewRevision": preview["revision"]}
        with (patch("content_factory.article_review_views.check_approval_comments", return_value=None),
              patch("content_factory.article_review_views.remote_review", return_value=snapshot) as remote):
            self.assertEqual(visual.editor_approval_error(self.run, preview, {}).status_code, 409)
            remote.assert_not_called()
            self.assertIsNone(visual.editor_approval_error(self.run, preview, request))
            web = {"reviewedRevision": "current-draft"}
            self.assertIsNone(visual.editor_approval_error(self.run, preview, web))
            self.assertIsNone(visual.editor_approval_error(self.run, preview, {**request, **web}))
            conflicting = {**request, "reviewedRevision": "different"}
            self.assertEqual(visual.editor_approval_error(self.run, preview, conflicting).status_code, 409)
            snapshot["pendingUpdate"] = True
            self.assertEqual(visual.editor_approval_error(self.run, preview, web).status_code, 409)
            self.assertEqual(visual.editor_approval_error(self.run, preview, request).status_code, 409)
            snapshot["pendingUpdate"] = False
            snapshot["setupPreviewRevision"] = "different"
            self.assertEqual(visual.editor_approval_error(self.run, preview, request).status_code, 409)

    def test_nested_pilot_requires_the_saved_candidate_editor_upgrade_before_approval(self):
        older_capture = {**preview(), "repository_id": 1265229176}
        with patch.object(visual, "editor_available", return_value=True):
            self.run.domain = "tthuynh.com.au"
            self.assertEqual(visual.editor_approval_error(self.run, older_capture, {}).status_code, 409)
            self.run.domain = "other.example"
            self.assertIsNone(visual.editor_approval_error(self.run, older_capture, {}))

    def test_model_led_update_rechecks_default_and_candidate_refs_independently(self):
        from .run_ownership import RunOwnershipConflict
        from .run_revision_child_admission import _verified_setup_edit

        preview = editor_preview()
        self.site.branch = "main"
        self.run.organization = self.organization
        self.run.result["branch_name"] = "feature/articles-edit"
        snapshot = {"revision": "current-draft", "setupPreviewRevision": preview["revision"],
            "candidateCommit": HEAD, "baseCommit": SOURCE, "sourceRef": "feature/articles-edit"}
        with (patch.object(visual, "visual_for", return_value=(preview, self.site)),
              patch("content_factory.run_review_source.verify_review_ref") as candidate,
              patch("content_factory.website_connections.verify_repository_head") as source):
            scope = _verified_setup_edit(self.run, snapshot, "current-draft")
            self.assertEqual(scope["default_sha"], SOURCE)
            self.assertEqual(scope["candidate_sha"], HEAD)
            source.assert_called_once_with(self.site, SOURCE)
            candidate.assert_called_once_with(self.site, "feature/articles-edit", HEAD)
            snapshot["sourceRef"] = "feature/articles-other"
            with self.assertRaises(RunOwnershipConflict):
                _verified_setup_edit(self.run, snapshot, "current-draft")

    def test_replaced_candidate_or_foreign_binding_cannot_project(self):
        self.run.result["setup_ladder"]["head_sha"] = "6" * 40
        self.assertIsNone(visual.founder_preview(self.run, self.organization))
        self.run.result["setup_ladder"]["head_sha"] = HEAD
        self.run.result[visual.KEY]["connection_generation"] += 1
        self.assertIsNone(visual.founder_preview(self.run, self.organization))
        self.assertTrue(visual.projection(self.run, SimpleNamespace(organization=self.organization))["setupPreviewRequired"])

    def test_automatic_path_holds_missing_or_design_without_posting_approval(self):
        from .website_prepare import _setup_owner_action, approve_prepared_setup
        context = SimpleNamespace(organization=self.organization)
        config = SimpleNamespace(website_connection=self.site)
        self.run.result.pop(visual.KEY)
        self.assertEqual(approve_prepared_setup(self.run, context, config, user=Mock()), {"status": "pending"})
        self.run.result[visual.KEY] = preview(kind="design")
        response = approve_prepared_setup(self.run, context, config, user=Mock())
        self.assertEqual(response, {"status": "pending"})
        self.site.organization = self.organization
        action = _setup_owner_action(self.run, {"status": "design_preview_ready"}, self.site)
        self.assertIsNone(action)
        self.run.result[visual.KEY] = preview()
        self.assertEqual(_setup_owner_action(self.run, {"status": "preview_ready"}, self.site),
                         {"id": "review_setup", "label": "Review setup preview",
                          "run_id": self.run.run_id, "integration_pending": False})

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

    def test_manifest_proxy_checks_mime_digest_and_revision(self):
        data = b'{"version":1,"width":390,"height":1245,"elements":[]}'
        self.target["review_manifest"] = {"artifact_id": "5" * 64, "sha256": sha256(data).hexdigest()}
        self.response.headers["Content-Type"] = "application/json"
        self.response.iter_content.return_value = [data]
        response = self.get(asset="5" * 64)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(response.content, data)
        self.response.iter_content.return_value = [data + b" "]
        self.assertEqual(self.get(asset="5" * 64).status_code, 502)
        self.assertEqual(self.get(asset="5" * 64, digest="6" * 64).status_code, 404)
        self.assertEqual(self.remote.call_count, 2)

    def test_unlisted_asset_or_old_revision_never_contacts_worker(self):
        self.visual.return_value = (preview(kind="design"), Mock())
        self.assertEqual(self.get().status_code, 404)
        self.visual.return_value = (self.record, Mock())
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
    def test_bound_worker_refusal_remains_private_and_mismatched_proof_is_uncertain(self):
        run = run_data(preview(kind="design"))
        run.run_request.update(operation_id="operation-7", operation_attempt=1)
        scope = views.capture_rejection_scope(run)
        self.assertEqual(scope, {**{key: value for key, value in SCOPE.items() if key != "github_repo"},
                                 "source_sha": SOURCE, "candidate_sha": HEAD, "operation_id": "operation-7",
                                 "execution_id": "", "operation_attempt": 1})
        digest = sha256(json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        payload = {"capture_refusal": {"response_class": "proof_rejected", "binding_sha256": digest}}
        with (patch("founder_tools.services.user_may_use_organization", return_value=True),
              patch.object(visual, "bound_site", return_value=(Mock(), run.run_request)),
              patch("content_factory.website_connections.verify_repository_head"),
              patch("content_factory.vibe_marketing_views._content_factory_remote_config",
                    return_value={"base_url": "https://fixture.test", "enabled": True}),
              patch.object(views.http_client, "post", return_value=Mock(status_code=409, json=Mock(return_value=payload)))):
            response = views.WebsiteSetupPreviewRecoveryView.recover(Mock(), run, user=Mock())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(list(response.data), ["detail"])
        self.assertEqual(response.capture_rejection["response_class"], "proof_rejected")
        self.assertEqual(response.capture_rejection["source_sha"], SOURCE)
        self.assertIn("ended_at", response.capture_rejection)
        self.assertIsNone(views._capture_rejection(run, {"detail": "conflict"}))
        run.result["setup_ladder"]["head_sha"] = "a" * 40
        self.assertIsNone(views._capture_rejection(run, payload))
        run.result["setup_ladder"]["head_sha"] = HEAD
        run.run_request["operation_attempt"] = 2
        self.assertIsNone(views._capture_rejection(run, payload))
        run.run_request["operation_attempt"] = 1
        run.run_request["operation_id"] = "different"
        self.assertIsNone(views._capture_rejection(run, payload))

    def test_editor_request_upgrades_an_exact_saved_preview(self):
        run = run_data(preview())
        organization = SimpleNamespace(pk=3, domain="example.test")
        projection = {**preview(), "editor_available": True}
        updated = editor_preview()
        payload = {"run_id": run.run_id, "generation": 2, "state_version": 6, visual.KEY: updated}
        with (patch.object(views, "_resolve_run", return_value=(SimpleNamespace(organization=organization), run, None)),
              patch("founder_tools.services.user_may_use_organization", return_value=True),
              patch.object(visual, "bound_site", return_value=(Mock(), run.run_request)),
              patch.object(visual, "founder_preview", return_value=projection),
              patch("content_factory.website_connections.verify_repository_head"),
              patch("content_factory.vibe_marketing_views._content_factory_remote_config",
                    return_value={"base_url": "https://fixture.test", "enabled": True}),
              patch.object(views.http_client, "post", return_value=Mock(status_code=200, json=Mock(return_value=payload))) as post,
              patch.object(views, "_save_recovery", return_value=updated) as save):
            response = views.WebsiteSetupPreviewRecoveryView().post(Mock(data={"editor": True}), run.run_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"setupPreview": updated})
        self.assertEqual(post.call_args.kwargs["json"], {"editor": True})
        save.assert_called_once_with(run, organization, payload)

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

    def test_queued_response_retains_design_privately_and_does_not_send_approval(self):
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
        self.assertEqual(response.data, {"status": "preparing"})
        self.assertEqual(verify.call_args.args[1], SOURCE)
        self.assertTrue(post.call_args.args[0].endswith("/setup-preview/recover"))
        self.assertEqual(post.call_args.kwargs["json"], {})
        save.assert_called_once_with(run, organization, queued)


@override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True)
class SetupCaptureRecoveryTests(SimpleTestCase):
    def setUp(self):
        self.now = timezone.now()
        self.child = run_data(preview(kind="design"))
        self.child.result.update(status="design_preview_ready")
        self.child.result["setup_ladder"].update(tier="agentic")
        self.child.run_request.update(operation_id="original-operation", operation_attempt=1)
        self.op = SimpleNamespace(pk=8, generation=SCOPE["connection_generation"], attempts=4,
            connection_id=SCOPE["website_connection_id"], state="running", _claimed_at=self.now,
            receipt={"child_run_id": self.child.run_id, "setup_run_id": self.child.run_id}, payload={})
        self.row = Mock(payload={})
        self.lock = self.enterContext(patch("content_factory.website_models.WebsiteConnectionOperation.objects.select_for_update"))
        self.lock.return_value.filter.return_value.first.return_value = self.row
        self.enterContext(patch.object(views.transaction, "atomic", side_effect=nullcontext))
        self.recover = self.enterContext(patch.object(views.WebsiteSetupPreviewRecoveryView, "recover",
                                                     return_value=Mock(status_code=202)))
        self.alert = self.enterContext(patch("content_factory.website_staff_fixing._alert"))

    def advance(self, elapsed=timedelta()):
        return views.await_exact_setup(self.op, self.child, Mock(), user=Mock(), now=self.now + elapsed)

    def test_single_claim_held_through_restart_and_exact_callback_becomes_reviewable(self):
        self.assertTrue(self.advance())
        self.row.save.assert_called_once_with(update_fields=["payload"])
        self.op.payload = dict(self.row.payload)
        self.assertTrue(self.advance(timedelta(minutes=32)))
        self.assertEqual(self.op.state, "pending")
        self.assertIsNone(self.op.receipt["user_action"])
        self.child.result[visual.KEY] = preview()
        self.assertFalse(self.advance(views.CAPTURE_WINDOW))
        self.recover.assert_called_once()
        self.alert.assert_not_called()

    def test_transport_timeout_observes_full_lease_then_hands_off_once(self):
        self.recover.return_value.status_code = 502
        self.assertTrue(self.advance())
        self.assertTrue(self.advance(views.CAPTURE_WINDOW - timedelta(seconds=1)))
        self.alert.assert_not_called()
        self.assertTrue(self.advance(views.CAPTURE_WINDOW))
        self.assertEqual(self.op.state, "needs_attention")
        self.assertEqual(self.op.receipt["status"], "staff_fixing")
        self.assertIsNone(self.op.next_attempt_at)
        self.assertNotIn("user_action", self.op.receipt)
        self.assertEqual(self.op.receipt["staff_fixing"]["reason"], "setup_capture_unconfirmed")
        self.assertEqual(self.alert.call_args.args[1], "our_team_item")
        self.recover.assert_called_once()
        self.alert.assert_called_once()

    def test_bound_refusal_ends_after_callback_window_without_exposing_scope(self):
        proof = {**views.capture_rejection_scope(self.child), "response_class": "proof_rejected",
                 "ended_at": self.now.isoformat()}
        self.recover.return_value = Mock(status_code=409, capture_rejection=proof)
        self.assertTrue(self.advance())
        self.assertEqual(self.op.payload[views.CAPTURE_CLAIM]["result"], proof)
        self.assertNotIn(SOURCE, str(self.op.receipt))
        self.alert.assert_not_called()
        self.assertTrue(self.advance(views.CALLBACK_WINDOW))
        self.assertEqual(self.op.receipt["staff_fixing"]["repair_stop"], "setup_capture_rejected")
        self.assertEqual(self.alert.call_args.args[1], "repair_loop_exhausted")
        self.recover.assert_called_once()

    def test_conflict_without_proof_may_still_be_an_active_worker(self):
        self.recover.return_value = Mock(status_code=409, capture_rejection=None)
        self.assertTrue(self.advance())
        self.assertTrue(self.advance(views.CALLBACK_WINDOW))
        self.assertEqual(self.op.state, "pending")
        self.alert.assert_not_called()
        self.assertTrue(self.advance(views.CAPTURE_WINDOW))
        self.assertEqual(self.op.receipt["staff_fixing"]["repair_stop"], "setup_capture_unconfirmed")
        self.recover.assert_called_once()

    def test_no_claim_or_changed_lease_cannot_dispatch(self):
        self.lock.return_value.filter.return_value.first.return_value = None
        self.assertIsNone(self.advance())
        self.lock.return_value.filter.return_value.first.return_value = self.row
        self.row.payload = {views.CAPTURE_CLAIM: {"run": self.child.run_id}}
        self.assertIsNone(self.advance())
        self.recover.assert_not_called()
        self.alert.assert_not_called()

    def test_unrecoverable_capture_allows_late_mirror_and_then_exits(self):
        self.child.result.pop("setup_ladder")
        self.assertTrue(self.advance())
        self.assertTrue(self.advance(views.CALLBACK_WINDOW))
        self.assertEqual(self.op.receipt["status"], "staff_fixing")
        self.recover.assert_not_called()
        self.alert.assert_called_once()

    def sparse_mirror(self):
        ladder = self.child.result.pop("setup_ladder")
        self.assertTrue(self.advance())
        self.assertTrue(self.advance(timedelta(minutes=2)))
        self.recover.assert_not_called()
        claim = self.op.payload[views.CAPTURE_CLAIM]
        self.assertIs(claim["attempted"], False)
        self.assertEqual(claim["until"], (self.now + views.CALLBACK_WINDOW).isoformat())
        self.row.payload = dict(self.op.payload)  # Saved by the previous prepare poll.
        self.child.result["setup_ladder"] = ladder

    def test_late_candidate_upgrade_claims_once_without_extending_the_original_limit(self):
        self.sparse_mirror()
        self.assertTrue(self.advance(views.CALLBACK_WINDOW - timedelta(seconds=1)))
        claim = self.row.payload[views.CAPTURE_CLAIM]
        self.assertIs(claim["attempted"], True)
        self.assertEqual(claim["until"], (self.now + views.CAPTURE_WINDOW).isoformat())
        self.op.payload = dict(self.row.payload)
        self.assertTrue(self.advance(views.CALLBACK_WINDOW))
        self.assertTrue(self.advance(views.CAPTURE_WINDOW - timedelta(seconds=1)))
        self.alert.assert_not_called()
        self.assertTrue(self.advance(views.CAPTURE_WINDOW))
        self.assertEqual(self.op.receipt["staff_fixing"]["repair_stop"], "setup_capture_unconfirmed")
        self.recover.assert_called_once()
        self.row.save.assert_called_once()

    def test_late_candidate_cannot_reopen_expired_grace_or_displace_a_winning_claim(self):
        self.sparse_mirror()
        self.row.payload = {views.CAPTURE_CLAIM: {**self.row.payload[views.CAPTURE_CLAIM], "attempted": True}}
        self.assertIsNone(self.advance(timedelta(minutes=3)))
        self.alert.assert_not_called()
        self.row.payload = dict(self.op.payload)
        self.assertTrue(self.advance(views.CALLBACK_WINDOW))
        self.assertEqual(self.op.receipt["staff_fixing"]["repair_rounds"], 0)
        self.recover.assert_not_called()
        self.row.save.assert_not_called()

    def test_late_candidate_refusal_preserves_the_original_callback_deadline(self):
        self.sparse_mirror()
        proof = {**views.capture_rejection_scope(self.child), "response_class": "proof_rejected",
                 "ended_at": (self.now + timedelta(minutes=3)).isoformat()}
        self.recover.return_value = Mock(status_code=409, capture_rejection=proof)
        self.assertTrue(self.advance(timedelta(minutes=3)))
        self.assertTrue(self.advance(views.CALLBACK_WINDOW))
        self.assertEqual(self.op.receipt["staff_fixing"]["repair_stop"], "setup_capture_rejected")
        self.recover.assert_called_once()

    def test_late_candidate_exact_mirror_needs_no_recovery(self):
        self.sparse_mirror()
        self.child.result[visual.KEY] = preview()
        self.assertFalse(self.advance(timedelta(minutes=3)))
        self.recover.assert_not_called()
        self.alert.assert_not_called()

    def test_active_closed_approved_and_unbound_runs_never_queue_or_stop(self):
        for status in ("running", "cancelled", "denied", "completed", "blocked", "failed"):
            self.child.status = status
            self.assertFalse(self.advance())
        self.child.status = "awaiting_approval"
        self.child.approval_state = "approved"
        self.assertFalse(self.advance())
        self.child.approval_state = "approval_required"
        self.child.run_request = {}
        self.assertFalse(self.advance())
        self.recover.assert_not_called()
        self.alert.assert_not_called()
