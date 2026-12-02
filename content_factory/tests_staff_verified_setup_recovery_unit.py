"""Verified setup recovery admits only a new review child from exact retained proof."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from . import staff_verified_setup_recovery as recovery
from . import website_setup_preview as preview
from .website_contract import WebsiteAuthorityError


class VerifiedSetupRecoveryTests(SimpleTestCase):
    def setUp(self):
        from .website_connections import contract_for

        self.org = SimpleNamespace(domain="fixture.test")
        site = SimpleNamespace(pk=uuid4(), organization=self.org, organization_id=19, state="connected",
            generation=2, repository_id=30, github_repo="fixture/site", branch="main", app_root="site",
            configuration_version=3, installation_id=40)
        original_id = str(uuid4())
        self.original = SimpleNamespace(run_id=original_id, organization=self.org, domain=self.org.domain,
            github_repo=site.github_repo, slack_user_id="fixture-actor")
        self.site = site
        self.scope = {key: contract_for(site)[key] for key in recovery.SCOPED_FIELDS}
        self.scope.update(original_run_id=original_id, original_generation=0, original_state_version=66,
            original_website_operation_id=str(uuid4()), original_website_operation_attempt=1,
            source_sha="a" * 40, deletion_epoch=0)
        self.proof = {**self.scope, **{key: "b" * 64 for key in recovery.HASH_KEYS},
                      "version": 1, "verification_verified": True, "editor_ready": True}
        self.prepare = SimpleNamespace(pk=uuid4(), connection=site, state="needs_attention", save=Mock(),
            receipt={"status": "needs_attention", "reason_code": recovery.STOP, "current_step": "setup",
                "child_run_id": original_id, "setup_run_id": original_id, "last_child_run_id": original_id})

    def test_snapshot_requires_a_terminal_expiry_and_current_operation(self):
        from .website_connections import contract_for

        self.prepare.payload = {"requested_by_user_id": "7", "company_id": "6"}
        founder = {"user": SimpleNamespace(pk=7, is_active=True), "company": SimpleNamespace(pk=6)}
        self.original.approval_state = "not_required"
        self.original.resume_available = False
        self.original.run_request = {**contract_for(self.site), "expected_source_sha": self.scope["source_sha"], "deletion_epoch": 0}
        operation = SimpleNamespace(pk=uuid4(), action="workflow", state="failed",
            payload={"workflow": recovery.WORKFLOW, "run_id": self.original.run_id, "expected_source_sha": self.scope["source_sha"]})
        with patch.object(recovery, "founder_context", return_value=(None, founder)), \
             patch.object(recovery, "deletion_epoch", return_value=0), \
             patch.object(recovery, "validate_operation", return_value=operation), \
             patch("content_factory.run_ownership.owner_receipt", return_value=None), \
             patch("content_factory.run_ownership.user_stop_intent", return_value=False), \
             patch.object(recovery.ContentFactoryRun, "objects") as runs:
            runs.filter.return_value.first.return_value = self.original
            for state, code, message, accepted in (
                    ("failed", recovery.SESSION_EXPIRED, "", True),
                    ("failed", recovery.STOP, "Articles directory scaffolding failed: SDK session expired", True),
                    ("failed", recovery.STOP, "Website authority changed", False),
                    ("failed", "unknown_failure", "SDK session expired", False),
                    ("cancelled", recovery.SESSION_EXPIRED, "SDK session expired", False),
                    ("running", recovery.SESSION_EXPIRED, "SDK session expired", False)):
                with self.subTest(state=state, code=code, message=message):
                    self.original.status = state
                    self.original.error = message
                    self.original.result = {"error_code": code, "generation": 0, "state_version": 66}
                    if accepted:
                        self.assertIs(recovery._snapshot(self.prepare, self.original.run_id)[0], self.original)
                    else:
                        with self.assertRaises(WebsiteAuthorityError):
                            recovery._snapshot(self.prepare, self.original.run_id)

    def test_proof_must_match_original_scope_and_include_all_private_captures(self):
        self.assertEqual(recovery._verified(self.proof, self.scope, self.original), self.proof)
        for changed in ({"editor_ready": False}, {"capture_sha256": None}, {"source_sha": "c" * 40},
                        {"original_state_version": "66"}, {"files": {}}, {"legacy_source_v1": {}},
                        {"connection_generation": 3}):
            with self.subTest(change=changed), self.assertRaises(WebsiteAuthorityError):
                recovery._verified({**self.proof, **changed}, self.scope, self.original)

    def test_reservation_saves_one_child_without_spending_or_changing_original(self):
        before = {**self.original.__dict__}
        with patch.object(recovery, "authority_guard", side_effect=lambda *_a, **_k: nullcontext(self.site)), \
             patch.object(recovery, "_snapshot", return_value=(self.original, self.scope, {})), \
             patch.object(recovery.WebsiteConnectionOperation, "objects") as operations, \
             patch.object(recovery.ContentFactoryRun, "objects") as runs:
            operations.select_for_update.return_value.get.return_value = self.prepare
            operation = SimpleNamespace(pk=uuid4(), payload={}, save=Mock())
            operations.create.side_effect = lambda **values: (setattr(operation, "payload", values["payload"]) or operation)
            args = {"by_user": SimpleNamespace(pk=7), "key": "trace", "note": "Recover exact private proof"}
            claim = recovery._reserve(self.prepare, self.original.run_id, self.proof, **args)
            self.assertEqual(recovery._reserve(self.prepare, self.original.run_id, self.proof, **args), claim)
            self.assertEqual(self.original.__dict__, before)
            self.assertEqual(recovery.target(self.prepare), self.original.run_id)
            operations.create.assert_called_once()
            runs.create.assert_called_once()
            child = runs.create.call_args.kwargs
            self.assertNotEqual(child["run_id"], self.original.run_id)
            self.assertEqual(child["approval_state"], "not_required")
            self.assertEqual(child["run_request"][recovery.CHILD], claim["child"])
            self.assertEqual(child["run_request"]["source_setup_run_id"], self.original.run_id)
            self.assertFalse(any("budget" in field or field.startswith("roo_points_") for field in child["run_request"]))
            with self.assertRaises(WebsiteAuthorityError):
                recovery._reserve(self.prepare, self.original.run_id,
                    {**self.proof, "candidate_sha256": "c" * 64}, **args)

    def test_worker_authorization_echoes_only_the_current_exact_reserved_child(self):
        operation_id = uuid4()
        marker = {"version": 1, "run_id": str(uuid4()), "original_run_id": self.original.run_id, "operation_id": str(operation_id),
                  "verifier_receipt_sha256": self.proof["verifier_receipt_sha256"]}
        self.prepare.receipt[recovery.CLAIM] = {"state": "reserved", "child": marker, "proof": self.proof}
        operation = SimpleNamespace(pk=operation_id, action="workflow", state="running", payload={recovery.CHILD: marker,
            "workflow": recovery.WORKFLOW, "prepare_operation_id": str(self.prepare.pk),
            "configuration_revision": 3, "expected_source_sha": self.scope["source_sha"]})
        with patch.object(recovery, "validate_operation", return_value=operation), \
             patch.object(recovery, "_snapshot", return_value=(self.original, self.scope, {})) as checked, \
             patch.object(recovery.WebsiteConnectionOperation, "objects") as operations:
            operations.filter.return_value.first.return_value = self.prepare
            query = {"run_id": marker["run_id"], "expected_source_sha": self.scope["source_sha"]}
            self.assertEqual(recovery.authorized_child(self.site, query), marker)
            checked.assert_called_once_with(self.prepare, self.original.run_id)
            for changed in ({"run_id": self.original.run_id}, {"expected_source_sha": "c" * 40}):
                with self.subTest(change=changed), self.assertRaises(WebsiteAuthorityError):
                    recovery.authorized_child(self.site, {**query, **changed})
            self.site.configuration_version += 1
            with self.assertRaises(WebsiteAuthorityError):
                recovery.authorized_child(self.site, query)

    def test_missing_hosted_capture_does_not_reserve_or_admit_a_child(self):
        self.prepare.refresh_from_db = Mock()
        data = {"runId": self.original.run_id, "note": "Restore only the exact verified candidate"}
        with patch.object(recovery, "_snapshot", return_value=(self.original, self.scope, {})), \
             patch.object(recovery, "verify_repository_head") as git_head, \
             patch.object(recovery, "_request", return_value=(200, {**self.proof, "editor_ready": False})) as request, \
             patch.object(recovery, "_reserve") as reserve, patch.object(recovery, "_link") as link, \
             patch("content_factory.staff_operation_actions.snapshot", return_value={}), \
             patch("content_factory.staff_operation_actions._audit") as audit:
            result = recovery.execute(self.prepare, data=data, by_user=SimpleNamespace(pk=7), key="verify")
            self.assertEqual(result["status"], "refused")
            self.assertEqual(result["reason"], "setup_preview_verification_required")
            request.assert_called_once_with(self.original.run_id)
            git_head.assert_called_once_with(self.site, self.scope["source_sha"])
            reserve.assert_not_called()
            link.assert_not_called()
            self.assertEqual(audit.call_args.args[1]["outcome"], "refused")

    def test_acknowledgement_for_other_child_leaves_existing_reservation_held(self):
        self.prepare.refresh_from_db = Mock()
        marker = {"version": 1, "run_id": str(uuid4()), "original_run_id": self.original.run_id,
                  "operation_id": str(uuid4()), "operation_attempt": 1, "deletion_epoch": 0,
                  "verifier_receipt_sha256": self.proof["verifier_receipt_sha256"], "client_request_id": "saved"}
        receipt = {"state": "reserved", "child": marker, "configuration_revision": self.site.configuration_version}
        data = {"runId": self.original.run_id, "note": "Restore only the exact verified candidate"}
        with patch.object(recovery, "_snapshot", return_value=(self.original, self.scope, {})), \
             patch.object(recovery, "verify_repository_head"), \
             patch.object(recovery, "_request", side_effect=[(200, self.proof), (202, {"run_id": str(uuid4())})]) as request, \
             patch.object(recovery, "_reserve", return_value=receipt), patch.object(recovery, "_link") as link, \
             patch("content_factory.staff_operation_actions.snapshot", return_value={}), \
             patch("content_factory.staff_operation_actions._audit"):
            result = recovery.execute(self.prepare, data=data, by_user=SimpleNamespace(pk=7), key="verify")
            self.assertEqual(result["status"], "pending")
            link.assert_not_called()
            body = request.call_args.kwargs["body"]
            self.assertEqual(body[recovery.PROOF], self.proof)
            self.assertEqual(body[recovery.CHILD], marker)
            self.assertEqual(body["mode"], "verify_only")
            self.assertFalse(any("budget" in field or field.startswith("roo_points_") for field in body))

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=False)
    def test_verified_child_always_needs_exact_founder_review_and_can_open_only_a_draft(self):
        run = SimpleNamespace(workflow=recovery.WORKFLOW, run_request={recovery.CHILD: {"version": 1}})
        self.assertTrue(preview.required(run))
        self.assertEqual(preview.approval_effect(run, self.site), "draft_pr")
        run.run_request = {}
        self.assertFalse(preview.required(run))

    def test_follow_waits_for_the_exact_child_and_its_original_source(self):
        run_id = str(uuid4())
        marker = {"run_id": run_id, "original_run_id": self.original.run_id}
        self.prepare.receipt[recovery.CLAIM] = {"state": "reserved", "child": marker, "at": timezone.now().isoformat(),
            "proof": self.proof, "configuration_revision": self.site.configuration_version}
        child = SimpleNamespace(run_id=run_id, run_request={recovery.CHILD: marker}, status="approval_required",
            approval_state="approval_required", result={"article_system_setup": {"source_setup_run_id": "unrelated"}})
        action = {"id": "review_setup", "run_id": run_id}
        with patch.object(recovery.ContentFactoryRun, "objects") as runs, \
             patch.object(recovery, "_snapshot", return_value=(self.original, self.scope, {})), \
             patch("content_factory.website_prepare._persist_prepare_state", side_effect=lambda op, **_kw: op), \
             patch("content_factory.website_prepare._setup_owner_action", return_value=action) as owner:
            runs.filter.return_value.first.return_value = child
            recovery.follow(self.prepare, now=timezone.now())
            owner.assert_not_called()
            self.assertEqual(self.prepare.state, "pending")
            child.result["article_system_setup"]["source_setup_run_id"] = self.original.run_id
            recovery.follow(self.prepare, now=timezone.now())
            self.assertEqual(self.prepare.state, "needs_user")
            self.assertEqual(self.prepare.receipt["user_action"], action)
            self.assertTrue(recovery.holds(self.prepare))
