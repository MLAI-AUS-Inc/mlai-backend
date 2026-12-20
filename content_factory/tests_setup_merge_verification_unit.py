"""First-time setup merge proof, without database or provider access."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from . import service_views, website_connections as authority
from .website_contract import WebsiteAuthorityError


class SetupMergeVerificationUnitTests(SimpleTestCase):
    def setUp(self):
        self.base, self.head = "a" * 40, "b" * 40
        identifier = "11111111-1111-4111-8111-111111111111"
        self.website = SimpleNamespace(id=identifier, pk=identifier, generation=2,
            repository_id=123, github_repo="example/site", state="connected", verified_sha="",
            organization=SimpleNamespace(domain="example.test"), targets=Mock())
        self.website.targets.filter.return_value = []
        self.run = SimpleNamespace(run_id="setup-1", workflow="article_system_setup", status="completed",
            approval_state="approved", domain="example.test", github_repo="example/site",
            run_request={"website_connection_id": identifier, "connection_generation": 2,
                "repository_id": 123, "expected_source_sha": self.base},
            result={"status": "setup_pr_created", "source_sha": self.base, "branch_commit_sha": self.head,
                "resume_generation": 1,
                "article_system_setup": {"status": "pr_created", "setup_run_id": "setup-1",
                    "source_sha": self.base, "branch_commit_sha": self.head, "resume_generation": 1},
                "live_preview": {"status": "running", "exactRender": True, "commitSha": self.head},
                "directory_quality_gates": {"status": "passed", "local_build_skipped": False,
                    **{key: True for key in ("dependency_validation", "static_policy", "local_build",
                        "dom_slot_compliance", "publish_surface", "browser", "visual_style")}},
                "directory_quality_verification": {"status": "passed", "commit_sha": self.head,
                    "preview_identity": f"commit:{self.head}", "resume_generation": 1,
                    "task_id": "verification-1", "completed_at": "2026-10-09T10:45:37+00:00"}})

    def validate(self, head=None):
        with patch.object(authority.WebsiteConnection.objects, "get", return_value=self.website), \
                patch.object(authority, "verify_repository_head", return_value=self.base) as verify:
            authority.validate_setup_merge_source(self.run, head or self.head)
        verify.assert_called_once_with(self.website, self.base)

    def test_first_setup_uses_exact_approved_run_without_promoting_target(self):
        before = deepcopy(self.run.result)
        self.validate()
        self.assertEqual(self.run.result, before)
        self.assertEqual(self.website.verified_sha, "")
        self.website.targets.update_or_create.assert_not_called()

    def test_first_setup_without_a_pinned_source_uses_its_current_scan(self):
        # PawShare setup ccd3ea22 (23 Oct 2026): Prepare cannot pin a source for a
        # site with no verified SHA, so every Publish answered 409.
        self.run.run_request.pop("expected_source_sha")
        with patch("content_factory.website_hosted_build.current_scan_source", return_value=self.base):
            self.validate()
        for scan in ("c" * 40, None):
            with self.subTest(scan=scan), \
                    patch("content_factory.website_hosted_build.current_scan_source", return_value=scan), \
                    patch.object(authority, "observed_source_sha", return_value=""), \
                    self.assertRaises(WebsiteAuthorityError):
                self.validate()

    def test_first_setup_falls_back_to_the_observed_branch_head_when_the_scan_is_incomplete(self):
        # La Vie setup 6b19e4b1 (16 Nov 2026): the generation's only scan had
        # incomplete discovery, so current_scan_source was None and Publish 409'd.
        self.run.run_request.pop("expected_source_sha")
        scan = patch("content_factory.website_hosted_build.current_scan_source", return_value=None)
        with scan, patch.object(authority, "observed_source_sha", return_value=self.base):
            self.validate()
        for observed in ("c" * 40, ""):
            with self.subTest(observed=observed), scan, \
                    patch.object(authority, "observed_source_sha", return_value=observed), \
                    self.assertRaises(WebsiteAuthorityError):
                self.validate()
        with self.subTest("hosted sites keep the complete-scan rule"), scan, \
                patch.object(authority, "observed_source_sha", return_value=self.base), \
                patch("content_factory.website_hosted_build.enabled", return_value=True), \
                self.assertRaises(WebsiteAuthorityError):
            self.validate()

    def code_review(self):
        # La Vie setup c12e1329 (23 Oct 2026): the preview worker could not run the
        # app, so the founder approved the branch diff instead of a hosted preview.
        self.run.result.update(preview_runtime_unsupported=True,
            live_preview={"status": "unavailable", "exactRender": False, "commitSha": "", "platformStatus": "unsupported_runtime"},
            directory_quality_verification={"status": "code_review_ready", "task_id": "verification-1",
                "completed_at": "2026-10-23T03:41:45+00:00", "commit_sha": ""})
        self.run.result["directory_quality_gates"].update(status="failed", failed_gate="browser", browser=False, visual_style=False)
        self.run.result["article_system_setup"]["preview_runtime_unsupported"] = True

    def test_an_approved_code_review_setup_merges_its_exact_head(self):
        self.code_review()
        self.validate()

    def test_code_review_still_requires_approval_build_quality_and_the_exact_head(self):
        self.code_review()
        valid = deepcopy(self.run.result)
        for label, change in (
            ("not code review", lambda r: r.pop("preview_runtime_unsupported")),
            ("no code review proof", lambda r: r["directory_quality_verification"].update(status="failed")),
            ("local build failed", lambda r: r["directory_quality_gates"].update(local_build=False)),
            ("local build skipped", lambda r: r["directory_quality_gates"].update(local_build_skipped=True)),
            ("source quality failed", lambda r: r["directory_quality_gates"].update(dom_slot_compliance=False)),
            ("different head", lambda r: r.update(branch_commit_sha="c" * 40)),
        ):
            with self.subTest(label):
                self.run.result = deepcopy(valid)
                change(self.run.result)
                with self.assertRaises(WebsiteAuthorityError):
                    self.validate()
        self.run.result = deepcopy(valid)
        self.run.approval_state = "approval_required"
        with self.assertRaises(WebsiteAuthorityError):
            self.validate()

    def test_a_verified_site_never_falls_back_to_the_recorded_source(self):
        self.run.run_request.pop("expected_source_sha")
        self.website.verified_sha = self.base
        with patch("content_factory.website_hosted_build.current_scan_source", return_value=self.base), \
                self.assertRaises(WebsiteAuthorityError):
            self.validate()

    def test_adopted_kit_requires_its_actual_preview_head_and_full_proof(self):
        self.run.approval_state = "not_required"
        self.run.result.update(status="adopted", adopted=True, adoption_kit_preview_verified=True,
            verification_kit_required=True, build_verified=True, browser_verified=True, preview_commit_sha=self.head)
        self.run.result["article_system_setup"].update(status="adopted", adopted=True,
            build_verified=True, browser_verified=True, preview_commit_sha=self.head)
        self.validate()
        valid = deepcopy(self.run.result)
        for key, value in (("adoption_kit_preview_verified", False), ("preview_commit_sha", self.base),
                ("build_verified", False), ("browser_verified", False)):
            with self.subTest(key=key):
                self.run.result = deepcopy(valid)
                self.run.result[key] = value
                with self.assertRaises(WebsiteAuthorityError):
                    self.validate()

    def test_pending_setup_proof_only_permits_automatic_approval_explicitly(self):
        self.run.status, self.run.approval_state = "awaiting_approval", "approval_required"
        self.run.result["status"] = "preview_ready"
        self.run.result["article_system_setup"]["status"] = "preview_ready"
        self.assertEqual(authority._verified_setup_run_base(self.run, self.head, self.website), "")
        self.assertEqual(authority._verified_setup_run_base(self.run, self.head, self.website, automatic_approval=True), self.base)
        self.run.result["directory_quality_gates"]["browser"] = False
        self.assertEqual(authority._verified_setup_run_base(self.run, self.head, self.website, automatic_approval=True), "")

    def pending_setup(self):
        self.run.status, self.run.approval_state = "awaiting_approval", "approval_required"
        self.run.result["status"] = "preview_ready"
        self.run.result["article_system_setup"]["status"] = "preview_ready"
        self.run.result["live_preview"]["url"] = "https://preview.example/articles"
        self.website.configuration_version = 3

    def approve(self):
        from . import website_prepare as prepare
        config = SimpleNamespace(requires_review=False, website_connection=self.website)
        return prepare.approve_prepared_setup(self.run, SimpleNamespace(company=SimpleNamespace(pk="company")),
            config, user=SimpleNamespace(pk=1))

    def test_proven_preview_asks_for_review_when_automatic_approval_is_ineligible(self):
        # TalaThrive run af819ae1: a platform-deployed preview skips the local build,
        # so prepare looped on "Waiting for exact setup preview proof" with passed proof.
        self.pending_setup()
        self.run.result["directory_quality_gates"]["local_build_skipped"] = True
        ineligible = deepcopy(self.run.result)
        for change in ("skipped_local_build", "approval_required_status", "stale_verified_source"):
            with self.subTest(change=change):
                self.run.result, self.run.status, self.website.verified_sha = deepcopy(ineligible), "awaiting_approval", ""
                if change == "approval_required_status":
                    self.run.status = "approval_required"
                if change == "stale_verified_source":
                    self.run.result["directory_quality_gates"]["local_build_skipped"] = False
                    self.website.verified_sha = "c" * 40
                self.assertEqual(authority._verified_setup_run_base(self.run, self.head, self.website, automatic_approval=True), "")
                with patch.object(authority, "verify_repository_head") as verify:
                    outcome = self.approve()
                verify.assert_not_called()
                self.assertEqual(outcome, {"status": "needs_user", "user_action": {"id": "review_setup",
                    "label": "Review setup", "url": "https://preview.example/articles", "run_id": "setup-1"}})

    def test_unfinished_preview_proof_keeps_waiting(self):
        self.pending_setup()
        self.run.result["directory_quality_gates"]["local_build_skipped"] = True
        proven = deepcopy(self.run.result)
        for key, value in (("status", "running"), ("completed_at", None), ("commit_sha", self.base)):
            with self.subTest(key=key):
                self.run.result = deepcopy(proven)
                self.run.result["directory_quality_verification"][key] = value
                with self.assertRaises(WebsiteAuthorityError) as raised:
                    self.approve()
                self.assertEqual(raised.exception.code, "setup_preview_verification_required")
                self.assertTrue(raised.exception.retryable)

    def test_eligible_preview_is_still_approved_automatically(self):
        from . import vibe_marketing_views
        self.pending_setup()
        with patch.object(authority, "verify_repository_head", return_value=self.base) as verify, \
                patch.object(vibe_marketing_views.VibeMarketingRunControlView, "post",
                    return_value=SimpleNamespace(status_code=202, data={})) as control:
            self.assertEqual(self.approve(), {"status": "pending"})
        verify.assert_called_once_with(self.website, self.base)
        self.assertEqual(control.call_args.args[1:], ("setup-1", "approve"))

    def test_merged_setup_uses_the_reviewed_destination_from_v1_or_legacy_delivery(self):
        from .website_setup_merge_proof import _reviewed_target

        self.website.branch, self.website.app_root, self.website.blockers = "main", "", []
        self.run.run_request["branch"] = "main"
        merge = "c" * 40
        target = {"target_id": "news", "route_template": "/news/{category}/{slug}",
                  "publish_capability": "direct", "delivery_adapter": "react_component",
                  "contract_digest": "d" * 64, "live_marker": {"kind": "artifact_digest", "value": "e" * 64}}
        self.run.result.update(status="merged", merge_status="merged", merge_sha=merge, publish_targets=[target])
        self.run.result["article_system_setup"]["status"] = "merged"
        destination = {"default_publish_target_id": "news", "route_path": "/news"}
        original = deepcopy(self.run.result)
        for root, nested in (({}, destination), (destination, {}), (destination, destination)):
            with self.subTest(root=root, nested=nested):
                self.run.result = {**deepcopy(original), **root}
                self.run.result["article_system_setup"].update(nested)
                self.assertEqual(_reviewed_target(self.run, self.website, "news"), (self.head, merge, target))
        for conflicting in ({"default_publish_target_id": "other"}, {"route_path": "/other"}):
            with self.subTest(conflicting=conflicting):
                self.run.result = {**deepcopy(original), **destination}
                self.run.result["article_system_setup"].update({**destination, **conflicting})
                self.assertIsNone(_reviewed_target(self.run, self.website, "news"))
        self.run.result = deepcopy(original)
        self.assertIsNone(_reviewed_target(self.run, self.website, ""))
        self.run.result["default_publish_target_id"] = "news"
        self.run.result["article_system_setup"]["route_path"] = "/news"
        self.assertIsNone(_reviewed_target(self.run, self.website, "news"))
        self.run.result = deepcopy(original)
        self.run.result["article_system_setup"].update(destination)
        self.assertIsNone(_reviewed_target(self.run, self.website, "other"))
        self.run.result["live_preview"]["commitSha"] = self.base
        self.assertIsNone(_reviewed_target(self.run, self.website, "news"))

    def test_preserves_existing_target_proof_path(self):
        self.website.verified_sha = self.base
        self.website.targets.filter.return_value = [SimpleNamespace(contract={"verification": {
            "status": "preview_verified", "source_sha": self.head, "base_sha": self.base}})]
        self.run.result = {}
        self.validate()

    def test_rejects_changed_head_and_incomplete_or_stale_run_proof(self):
        original = deepcopy(self.run.result)
        changes = [
            ((), "branch_commit_sha", "c" * 40),
            ((), "source_sha", "c" * 40),
            ((), "status", "preview_ready"),
            ((), "resume_generation", True),
            ((), "manual_quality_gate_override", {"approved": True}),
            (("article_system_setup",), "branch_commit_sha", "c" * 40),
            (("article_system_setup",), "source_sha", "c" * 40),
            (("article_system_setup",), "setup_run_id", "other"),
            (("article_system_setup",), "resume_generation", 0),
            (("live_preview",), "exactRender", False),
            (("live_preview",), "commitSha", "c" * 40),
            (("directory_quality_verification",), "commit_sha", "c" * 40),
            (("directory_quality_verification",), "preview_identity", "commit:" + "c" * 40),
            (("directory_quality_verification",), "resume_generation", 0),
            (("directory_quality_verification",), "resume_generation", True),
            (("directory_quality_verification",), "status", "running"),
            (("directory_quality_verification",), "completed_at", None),
            (("directory_quality_verification",), "task_id", None),
            (("directory_quality_gates",), "local_build_skipped", True),
            (("directory_quality_gates",), "browser", False),
            (("directory_quality_gates",), "visual_style", False),
            (("directory_quality_gates",), "status", "failed"),
        ]
        for path, key, value in changes:
            with self.subTest(key=key, value=value):
                self.run.result = deepcopy(original)
                node = self.run.result
                for part in path:
                    node = node[part]
                node[key] = value
                with self.assertRaises(WebsiteAuthorityError):
                    self.validate()
        self.run.result = original
        with self.assertRaises(WebsiteAuthorityError):
            self.validate("c" * 40)

    def test_rejects_unapproved_cancelled_and_other_workflows(self):
        for key, value in (("approval_state", "pending"), ("status", "cancelled"), ("workflow", "article_generation")):
            with self.subTest(key=key):
                previous = getattr(self.run, key)
                setattr(self.run, key, value)
                with self.assertRaises(WebsiteAuthorityError):
                    self.validate()
                setattr(self.run, key, previous)

    def test_rejects_revoked_rebound_repository_and_changed_base(self):
        for key, value in (("state", "revoked"), ("generation", 3), ("repository_id", 999),
                ("verified_sha", "c" * 40)):
            with self.subTest(key=key):
                previous = getattr(self.website, key)
                setattr(self.website, key, value)
                with self.assertRaises(WebsiteAuthorityError):
                    self.validate()
                setattr(self.website, key, previous)
        with patch.object(authority.WebsiteConnection.objects, "get", return_value=self.website), \
                patch.object(authority, "verify_repository_head", side_effect=WebsiteAuthorityError("website_source_changed", "Changed")):
            with self.assertRaises(WebsiteAuthorityError):
                authority.validate_setup_merge_source(self.run, self.head)


class SetupMergeSnapshotUnitTests(SimpleTestCase):
    def setUp(self):
        self.existing = {"merge_status": "merged", "merged_at": "2026-10-09T11:41:48+00:00",
            "publish_merge_intent": {"run_id": "setup-1", "head_sha": "b" * 40},
            "article_system_setup": {"setup_run_id": "setup-1", "merge_status": "merged"}}
        self.incoming = {"status": "setup_pr_created", "merge_status": "not_merged",
            "source_sha": "a" * 40, "resume_generation": 1,
            "directory_quality_gates": {"status": "passed"},
            "article_system_setup": {"setup_run_id": "setup-1", "status": "pr_created",
                "merge_status": "not_merged", "mergeStatus": "not_merged",
                "generationReady": False, "publishingReady": False}}

    def test_worker_checkpoint_retains_confirmed_merge_in_nested_ui_without_readiness(self):
        before = deepcopy((self.existing, self.incoming))
        result = service_views._merge_django_owned_run_result(self.existing, self.incoming)
        self.assertEqual(result["merge_status"], "merged")
        setup = result["article_system_setup"]
        self.assertEqual((setup["merge_status"], setup["mergeStatus"]), ("merged", "merged"))
        self.assertEqual(setup["merged_at"], self.existing["merged_at"])
        self.assertEqual(setup["status"], "pr_created")
        self.assertIs(setup["generationReady"], False)
        self.assertIs(setup["publishingReady"], False)
        for key in ("status", "source_sha", "resume_generation", "directory_quality_gates"):
            self.assertEqual(result[key], self.incoming[key])
        self.assertEqual((self.existing, self.incoming), before)

    def test_later_polls_and_camel_case_identity_keep_the_same_merge_observation(self):
        for case in ("setup_run_id", "setupRunId"):
            with self.subTest(case=case):
                old, incoming = deepcopy(self.existing), deepcopy(self.incoming)
                old["article_system_setup"][case] = old["article_system_setup"].pop("setup_run_id")
                incoming["article_system_setup"][case] = incoming["article_system_setup"].pop("setup_run_id")
                first = service_views._merge_django_owned_run_result(old, incoming)
                second = service_views._merge_django_owned_run_result(first, incoming)
                self.assertEqual(first, second)
                self.assertEqual(second["article_system_setup"]["merge_status"], "merged")

    def test_missing_local_merge_observation_cannot_be_created_by_a_worker(self):
        for missing in ("merge_status", "merged_at", "article_system_setup"):
            with self.subTest(missing=missing):
                old = deepcopy(self.existing)
                old.pop(missing)
                incoming = deepcopy(self.incoming)
                incoming.update(merge_status="merged", merged_at=self.existing["merged_at"])
                result = service_views._merge_django_owned_run_result(old, incoming)
                self.assertEqual(result["article_system_setup"]["merge_status"], "not_merged")

    def test_different_or_missing_setup_identity_does_not_inherit_merge(self):
        for identifier in (None, "other-setup"):
            with self.subTest(identifier=identifier):
                incoming = deepcopy(self.incoming)
                incoming["article_system_setup"]["setup_run_id"] = identifier
                result = service_views._merge_django_owned_run_result(self.existing, incoming)
                self.assertEqual(result["article_system_setup"]["merge_status"], "not_merged")

    def test_sparse_or_malformed_setup_payload_is_not_filled_with_authority(self):
        for value in (None, {}, [], "invalid"):
            with self.subTest(value=value):
                incoming = {"article_system_setup": value}
                result = service_views._merge_django_owned_run_result(self.existing, incoming)
                self.assertEqual(result["article_system_setup"], value)


class SetupSourceReverificationUnitTests(SimpleTestCase):
    def setUp(self):
        import uuid
        self.website = SimpleNamespace(pk=uuid.uuid4(), generation=2, repository_id=123,
            github_repo="example/site", app_root="", branch="main", state="connected",
            installation_id="456", configuration_version=3, authorized_by=SimpleNamespace(pk=8),
            organization=SimpleNamespace(domain="example.test"), targets=Mock())
        self.config = SimpleNamespace(default_publish_target_id=None)
        self.target = None
        self.website.targets.filter.side_effect = lambda **kwargs: SimpleNamespace(
            first=lambda: self.target if kwargs.get("target_key") == "featured" else None)
        self.op = SimpleNamespace(pk=uuid.uuid4(), connection=self.website, generation=2,
            payload={"source_sha": "b" * 40, "target_id": None, "scan_required": False,
                "owned_merge_run_id": "setup-1"}, receipt={}, attempts=0,
            next_attempt_at=None, save=Mock())

    def process(self, *, now=None, points_error=None, prior=None, reserve_error=None):
        from . import website_reconciliation as reconciliation, website_operations as operations
        from . import website_verification as verification
        # Load decorated view dependencies before replacing the shared transaction seam.
        from . import vibe_marketing_views  # noqa: F401
        with ExitStack() as stack:
            stack.enter_context(patch.object(reconciliation.transaction, "atomic", side_effect=lambda: nullcontext()))
            claimed = stack.enter_context(patch.object(reconciliation.WebsiteConnectionOperation.objects, "select_for_update"))
            claimed.return_value.select_related.return_value.filter.return_value.first.return_value = self.op
            stored = stack.enter_context(patch.object(reconciliation.WebsiteConnectionOperation.objects, "filter"))
            stored.return_value.update.return_value = 1
            # The workflow operation previously reserved under this source's rescan key.
            stored.return_value.first.return_value = prior
            stack.enter_context(patch.object(authority, "authority_guard", side_effect=lambda *a, **kw: nullcontext(self.website)))
            stack.enter_context(patch.object(authority, "require_unlocked_remote_call"))
            owned = stack.enter_context(patch.object(reconciliation, "_find_owned_merge"))
            stack.enter_context(patch.object(reconciliation.OrganizationContentConfig.objects, "get", return_value=self.config))
            stack.enter_context(patch("content_factory.vibe_marketing_views._content_factory_remote_config",
                return_value={"enabled": True, "base_url": "https://worker.example.test"}))
            stack.enter_context(patch("content_factory.vibe_marketing_views._content_factory_headers", return_value={}))
            points = stack.enter_context(patch("content_factory.vibe_marketing_views._require_roo_points_for_ai_agent",
                return_value=(points_error, 6)))
            actor = stack.enter_context(patch("content_factory.vibe_marketing_views.founder_actor_id_for_user", return_value="mlai_user:8"))
            create = stack.enter_context(patch("content_factory.vibe_marketing_views._create_local_run",
                return_value=SimpleNamespace(run_id="current-source-scan")))
            reserve = stack.enter_context(patch.object(operations, "reserve_workflow_operation", side_effect=reserve_error))
            bind = stack.enter_context(patch.object(operations, "bind_operation_run"))
            post = stack.enter_context(patch("integrations.http_client.post", return_value=SimpleNamespace(
                raise_for_status=lambda: None, json=lambda: {"run_id": "current-source-scan"})))
            proof = {"source_sha": "b" * 40}
            discover = stack.enter_context(patch.object(verification, "discover_source_attestation", return_value=proof))
            ci = stack.enter_context(patch.object(verification, "record_ci_attestation",
                return_value=SimpleNamespace(pk="ci-1", receipt=proof)))
            live = stack.enter_context(patch.object(verification, "verify_live_deployment",
                return_value=SimpleNamespace(pk="live-1")))
            result = reconciliation._process_source_reverification(self.op.pk, now or timezone.now())
        final = stored.return_value.update.call_args.kwargs
        return SimpleNamespace(result=result, receipt=final["receipt"], state=final["state"], stored=stored,
            reserve=reserve, bind=bind, post=post, create=create, discover=discover, ci=ci, live=live, owned=owned,
            points=points, actor=actor)

    def test_owned_first_setup_without_target_dispatches_current_source_scan_once(self):
        observed = self.process()
        self.assertEqual(observed.result, "pending")
        self.assertEqual(observed.receipt["scan_run_id"], "current-source-scan")
        self.assertEqual(observed.receipt["code"], "verified_target_required")
        observed.post.assert_called_once()
        payload = observed.post.call_args.kwargs["json"]
        self.assertEqual(payload["expected_source_sha"], "b" * 40)
        self.assertEqual(payload["website_connection_id"], str(self.website.pk))
        self.assertEqual(payload["connection_generation"], 2)
        self.assertIs(payload["force_refresh"], True)
        from .contract import CONTENT_FACTORY_REQUEST_SOURCE
        self.assertEqual(payload["request_source"], CONTENT_FACTORY_REQUEST_SOURCE)
        self.assertEqual(payload["slack_user_id"], "mlai_user:8")
        self.assertEqual(payload["scan_purpose"], "setup")
        for key in ("scaffold_if_missing", "auto_setup_preview", "generate_components"):
            self.assertIs(payload[key], False)
        self.assertIs(payload["roo_points_authorized"], True)
        self.assertEqual(payload["roo_points_action"], "repo_scan")
        self.assertEqual(payload["roo_points_cost"], 0)
        observed.points.assert_called_once_with(self.website.authorized_by, domain="example.test", action="repo_scan")
        self.assertEqual([args[0][0] for args in observed.actor.call_args_list],
            [self.website.authorized_by, self.website.authorized_by])
        observed.reserve.assert_called_once()
        self.assertEqual(observed.reserve.call_args.kwargs["workflow"], "repo_scan")
        observed.bind.assert_called_once()
        observed.owned.assert_not_called()
        observed.discover.assert_not_called()
        observed.ci.assert_not_called()
        observed.live.assert_not_called()

        self.op.receipt = observed.receipt
        observed = self.process(now=timezone.now() + timedelta(minutes=6))
        self.assertEqual(observed.result, "pending")
        self.assertEqual(observed.receipt["scan_run_id"], "current-source-scan")
        observed.post.assert_not_called()
        observed.reserve.assert_not_called()
        observed.live.assert_not_called()

    def test_scanned_default_target_proceeds_through_current_ci_and_live_verification(self):
        self.op.receipt = {"scan_run_id": "current-source-scan"}
        self.config.default_publish_target_id = "featured"
        self.target = SimpleNamespace(target_key="featured")
        observed = self.process()
        self.assertEqual(observed.result, "completed")
        self.assertEqual(observed.receipt["status"], "verified")
        self.assertEqual(observed.receipt["source_sha"], "b" * 40)
        observed.post.assert_not_called()
        observed.reserve.assert_not_called()
        observed.discover.assert_called_once_with(self.website, self.target, "b" * 40)
        observed.ci.assert_called_once_with({"source_sha": "b" * 40})
        observed.live.assert_called_once_with(self.config, data={"source_sha": "b" * 40})
        self.assertTrue(all(call.kwargs["generation"] == 2 for call in self.website.targets.filter.call_args_list))

    def test_owner_and_current_points_gate_are_required_before_dispatch(self):
        for missing in ("owner", "points"):
            with self.subTest(missing=missing):
                self.setUp()
                if missing == "owner":
                    self.website.authorized_by = None
                observed = self.process(points_error=object() if missing == "points" else None)
                self.assertEqual(observed.result, "pending")
                self.assertEqual(observed.receipt["code"],
                    "website_owner_review_required" if missing == "owner" else "roo_points_required")
                observed.post.assert_not_called()
                observed.reserve.assert_not_called()
                observed.bind.assert_not_called()
                observed.ci.assert_not_called()
                observed.live.assert_not_called()

    # TalaThrive (9 Oct): the reserved rescan failed with dispatch_child_missing,
    # then every hourly retry of the same key raised operation_key_conflict and
    # the repository_source_changed blocker never cleared.

    def rescan_id(self, observed):
        return observed.reserve.call_args.kwargs["payload"]["client_request_id"]

    def lookup_key(self, observed):
        return next(call.kwargs["idempotency_key"] for call in observed.stored.call_args_list
            if "idempotency_key" in call.kwargs)

    def test_a_failed_reserved_rescan_dispatches_under_a_fresh_identity(self):
        self.op.attempts = 124
        observed = self.process(prior=SimpleNamespace(state="failed"))
        first = f"source-rescan:{self.op.pk}"
        self.assertEqual(self.lookup_key(observed), f"{self.website.pk}:workflow:{first}")
        self.assertEqual(self.rescan_id(observed), f"{first}:1")
        self.assertEqual(observed.post.call_args.kwargs["json"]["client_request_id"], f"{first}:1")
        self.assertEqual((observed.result, observed.receipt["scan_run_id"]), ("pending", "current-source-scan"))
        # The count is persisted under this attempt's claim before dispatch.
        saved = observed.stored.return_value.update.call_args_list[0].kwargs["payload"]
        self.assertEqual(saved["rescan_dispatch"], 1)
        claimed = {"pk": self.op.pk, "attempts": 125, "state": "pending"}
        self.assertEqual([call.kwargs for call in observed.stored.call_args_list].count(claimed), 2)
        # A later attempt replays the fresh identity while its rescan is in flight.
        self.op.receipt = {}
        observed = self.process(prior=SimpleNamespace(state="running"), now=timezone.now() + timedelta(minutes=6))
        self.assertEqual(self.lookup_key(observed), f"{self.website.pk}:workflow:{first}:1")
        self.assertEqual(self.rescan_id(observed), f"{first}:1")
        self.assertEqual(self.op.payload["rescan_dispatch"], 1)

    def test_cancelled_denied_and_deleted_rescans_also_move_on(self):
        for state in ("cancelled", "denied", "deleted"):
            with self.subTest(state=state):
                self.setUp()
                self.op.payload["rescan_dispatch"] = 2
                observed = self.process(prior=SimpleNamespace(state=state))
                self.assertEqual(self.rescan_id(observed), f"source-rescan:{self.op.pk}:3")

    def test_completed_running_or_new_rescans_keep_the_original_identity(self):
        for prior in (None, SimpleNamespace(state="completed"), SimpleNamespace(state="running"),
                      SimpleNamespace(state="pending"), SimpleNamespace(state="blocked")):
            with self.subTest(prior=prior):
                self.setUp()
                observed = self.process(prior=prior)
                self.assertEqual(self.rescan_id(observed), f"source-rescan:{self.op.pk}")
                self.assertNotIn("rescan_dispatch", self.op.payload)
                self.assertEqual(observed.stored.return_value.update.call_count, 1)

    def test_a_conflict_retries_cannot_repair_stops_instead_of_hourly_retries(self):
        from .website_contract import WebsiteAuthorityError
        conflict = WebsiteAuthorityError("operation_key_conflict", "This request identity belongs to different or cancelled work.")
        for prior in (None, SimpleNamespace(state="completed")):
            with self.subTest(prior=prior):
                self.setUp()
                observed = self.process(prior=prior, reserve_error=conflict)
                self.assertEqual((observed.result, observed.state), ("needs_attention", "needs_attention"))
                self.assertEqual(observed.receipt["status"], "needs_attention")
                self.assertEqual(observed.receipt["code"], "operation_key_conflict")
                self.assertIs(observed.receipt["retryable"], False)
                self.assertIn("Scan the repository again", observed.receipt["message"])
                observed.post.assert_not_called()
                observed.bind.assert_not_called()

    def test_a_conflict_with_a_still_active_rescan_waits_for_it_to_settle(self):
        from .website_contract import WebsiteAuthorityError
        conflict = WebsiteAuthorityError("operation_key_conflict", "This request identity belongs to different or cancelled work.")
        observed = self.process(prior=SimpleNamespace(state="running"), reserve_error=conflict)
        self.assertEqual((observed.result, observed.state), ("pending", "pending"))
        self.assertEqual(observed.receipt["code"], "source_reverification_unavailable")
        self.assertIs(observed.receipt["retryable"], True)
        observed.post.assert_not_called()

    def test_a_claim_lost_before_the_fresh_identity_is_saved_never_dispatches(self):
        from . import website_reconciliation as reconciliation
        with patch.object(reconciliation.WebsiteConnectionOperation.objects, "filter") as stored:
            stored.return_value.first.return_value = SimpleNamespace(state="failed")
            stored.return_value.update.return_value = 0
            with self.assertRaises(WebsiteAuthorityError) as raised:
                reconciliation._source_rescan_request(self.op, self.website, 1)
        self.assertEqual(raised.exception.code, "website_operation_cancelled")
        self.assertNotIn("rescan_dispatch", self.op.payload)
