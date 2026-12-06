"""Authenticated merged-source promotion and pending/cancel fences without a database."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock,patch
from contextlib import nullcontext
from django.test import SimpleTestCase,override_settings
from . import website_hosted_verification as hosted,website_verification as verification,website_goal as goals
from . import website_verifier_recovery as recovery
from .website_contract import WebsiteAuthorityError,evidence_digest
from . import tests_prepare_permissions_unit as permission_fixtures


@override_settings(ARTICLES_HOSTED_ATTESTATION_ENABLED=True,ARTICLES_HOSTED_VERIFICATION_ENABLED=True,ARTICLES_WEBSITE_GOAL_RUNNER_ENABLED=True,ARTICLES_WEBSITE_GOAL_ENROLLED_ORGANIZATIONS=["7"],ARTICLES_FAILURE_TAXONOMY_POLICY_ENABLED=True,ARTICLES_FAILURE_TAXONOMY_ENROLLED_ORGANIZATIONS=["7"])
class HostedPromotionTests(SimpleTestCase):
    def fixture(self):
        value=permission_fixtures.PrepareVerificationRuntimeTests();value.setUp()
        for key in ("domain","app_root","branch"):value.sealed.pop(key,None)
        value.sealed.update(schema_version=2,adapter_version=1,environment_fingerprint="f"*64)
        value.sealed["evidence_digest"]=evidence_digest({k:v for k,v in value.sealed.items() if k!="evidence_digest"})
        value.origin.payload.update(workflow="hosted_native_verification",source_run_id="setup-parent")
        value.origin.state="completed"
        value.origin.payload["binding"]={**value.sealed,"run_id":"native-run","source_run_id":"setup-parent","expected_source_sha":value.website.verified_sha}
        value.origin.refresh_from_db=Mock()
        return value

    def promote(self,value,proof=None):
        from .website_models import WebsiteConnection
        with value.boundaries(),patch.object(WebsiteConnection.objects,"get",return_value=value.website),patch.object(hosted,"remote_request",return_value={"status":"completed","run_id":"native-run","verification":proof or value.sealed}),patch("content_factory.website_operations.validate_operation",return_value=value.origin):
            return verification.record_ci_attestation({**value.sealed,"run_id":"native-run","source_run_id":"setup-parent"},origin="authenticated_hosted")

    def test_real_promotion_and_saved_receipt_work_without_customer_ci_grants(self):
        value=self.fixture();op=self.promote(value)
        self.assertEqual(op.receipt["attestation_origin"],"authenticated_hosted")
        self.assertEqual(value.target.contract["verification"]["source_sha"],value.website.verified_sha)
        self.assertTrue(value.target.capabilities["publishingReady"])
        self.assertTrue(value.target.capabilities["previewSupported"])
        self.assertFalse(any(call.kwargs.get("permission_profile")=="ci_evidence" for call in value.tokens.call_args_list))
        value.target.contract["verification"]=dict(op.receipt,status="verified")
        with value.boundaries(),patch("content_factory.website_operations.validate_operation",return_value=value.origin):
            self.assertEqual(verification.current_ci_attestation(value.website,value.target)["attestation_origin"],"authenticated_hosted")

    def test_failed_render_digest_wrong_scope_or_unknown_environment_cannot_promote(self):
        for changes in ({"browser":False},{"source_sha":"b"*40},{"environment_fingerprint":"unknown"},{"schema_version":True},{"connection_generation":True},{"evidence_digest":"e"*64}):
            value=self.fixture();bad={**value.sealed,**changes}
            if "evidence_digest" not in changes:bad["evidence_digest"]=evidence_digest({k:v for k,v in bad.items() if k!="evidence_digest"})
            with self.subTest(changes=changes),self.assertRaises(WebsiteAuthorityError):self.promote(value,bad)
            value.target.save.assert_not_called()

    def test_foreign_parent_or_cancelled_original_operation_never_fetches_service_proof(self):
        value=self.fixture()
        with patch("content_factory.website_operations.validate_operation",return_value=value.origin),patch.object(hosted,"remote_request") as fetch:
            with self.assertRaises(WebsiteAuthorityError):hosted.read_completed_proof(value.website,{**value.sealed,"run_id":"native-run","source_run_id":"foreign-parent"})
            value.origin.state="cancelled"
            with self.assertRaises(WebsiteAuthorityError):hosted.read_completed_proof(value.website,{**value.sealed,"run_id":"native-run","source_run_id":"setup-parent"})
        fetch.assert_not_called()

    def test_public_attestation_input_cannot_choose_hosted_origin(self):
        data={"attestation_origin":"authenticated_hosted","source_sha":"a"*40}
        with patch.object(verification,"record_ci_attestation",return_value=SimpleNamespace(receipt={})) as record:
            verification.WebsiteCiAttestationView().post(SimpleNamespace(data=data))
        self.assertEqual(record.call_args.kwargs,{})

    def test_hosted_permission_plan_needs_no_customer_workflow_or_ci_reads(self):
        from .tests_prepare_permissions_unit import projected_permissions
        value=permission_fixtures.PrepareVerificationRuntimeTests();value.setUp()
        from .website_journey import project_journey
        baseline=projected_permissions(integration=False,build=False,deployed=False,workflows=False,checks=False,statuses=False)
        with patch("content_factory.website_journey.mapping",wraps=goals.mapping):
            result=project_journey(company_id="9",domain="fixture.test",website={"connectionId":"site","connectionGeneration":3,"repositoryId":123,"status":"connected","repositoryAccessVerified":True},
                capabilities={"githubConnected":True,"repositoryAccessVerified":True,"repositoryWritable":True},proof={"hostedVerificationSelected":True},permissions={"workflows":False,"checks":False,"statuses":False})
        self.assertEqual(result["prerequisites"]["permissions"]["status"],"complete")
        self.assertEqual(baseline["prerequisites"]["permissions"]["status"],"needs_action")


class HostedReconciliationTests(SimpleTestCase):
    def boundaries(self,outcome,*,cancelled=False,retry_payload=None,child=None):
        from workflow_runs.models import ContentFactoryRun
        child=child or SimpleNamespace(state="cancelled" if cancelled else "pending",receipt={},refresh_from_db=Mock(),save=Mock())
        payload={"run_id":"native-job","source_run_id":"setup-parent", **(retry_payload or {})}
        changes=Mock()
        return child,changes,(
            patch.object(hosted,"request_for",return_value=(child,payload)),
            patch.object(hosted,"remote_request",return_value=outcome),
            patch("content_factory.website_sealed_candidate.authenticated_request", return_value=outcome),
            patch.object(hosted,"authority_guard",return_value=nullcontext()),
            patch.object(ContentFactoryRun.objects,"filter",return_value=changes),
        )

    def call(self,outcome,*,cancelled=False,op=None,retry_payload=None,child=None):
        from contextlib import ExitStack
        child,changes,boundaries=self.boundaries(outcome,cancelled=cancelled,retry_payload=retry_payload,child=child)
        with ExitStack() as stack:
            for boundary in boundaries:stack.enter_context(boundary)
            record=stack.enter_context(patch.object(verification,"record_ci_attestation",return_value=SimpleNamespace(pk="proof-operation")))
            result=hosted.advance(op or SimpleNamespace(receipt={}),SimpleNamespace(organization="organization"),None,None,"a"*40)
        return result,child,changes,record

    def test_pending_never_promotes_and_completed_binds_parent_and_origin(self):
        result,child,_,record=self.call({"status":"running","run_id":"native-job"})
        self.assertEqual(result,{"status":"pending"});self.assertEqual(child.state,"running");record.assert_not_called()
        proof={"source_sha":"a"*40}
        result,child,changes,record=self.call({"status":"completed","run_id":"native-job","verification":proof,"usage":{"model_usd":0}})
        self.assertEqual(result,{"status":"completed","operation_id":"proof-operation"})
        self.assertEqual(child.state,"completed")
        record.assert_called_once_with({**proof,"run_id":"native-job","source_run_id":"setup-parent"},origin="authenticated_hosted")
        self.assertEqual(changes.update.call_args.kwargs["result"]["usage"],{"model_usd":0})

    def test_foreign_response_and_cancellation_cannot_promote(self):
        for outcome,cancelled in (({"status":"completed","run_id":"another-job"},False),({"status":"completed","run_id":"native-job"},True),({"status":"cancelled","run_id":"native-job"},False)):
            with self.subTest(outcome=outcome,cancelled=cancelled),self.assertRaises(WebsiteAuthorityError):
                self.call(outcome,cancelled=cancelled)

    @staticmethod
    def typed_failure(code, *, run_id="native-job", sha="a"*40, candidate="b"*64, **details):
        return {"status": "failed", "run_id": run_id, "source_sha": sha, "candidate_sha256": candidate,
            "failure": {"schema_version": 2, "code": code, "stage": "build", "diagnostic_sha256": "c"*64,
                        "candidate_sha256": candidate, **details}}

    @staticmethod
    def request_scope(**details):
        return {"run_id": "native-job", "expected_source_sha": "a"*40, "publishing_inputs_digest": "b"*64, **details}

    @override_settings(ARTICLES_HOSTED_VERIFIER_MEMORY_LARGE_ENABLED=True)
    def test_verified_memory_evidence_schedules_the_same_candidate_once(self):
        op = SimpleNamespace(receipt={"hosted_verification_run_id": "native-job", "setup_run_id": "setup-parent"})
        scope = self.request_scope()
        outcome = self.typed_failure(recovery.RESOURCE_FAILURE)
        result, child, changes, record = self.call(outcome, op=op, retry_payload=scope)
        self.assertEqual(result, {"status": "pending"})
        self.assertEqual(child.receipt["verification_failure"], outcome["failure"])
        self.assertEqual(changes.update.call_args.kwargs["result"]["verification_failure"], outcome["failure"])
        self.assertEqual(op.receipt["setup_run_id"], "setup-parent")
        self.assertNotIn("hosted_verification_run_id", op.receipt)
        self.assertEqual(op.receipt[recovery.PUBLIC], {"stage": "build", "state": "verifying", "support_reference": "c"*12})
        record.assert_not_called()
        # A controller reload reads equivalent immutable scope and retry input.
        reload = SimpleNamespace(receipt=deepcopy(op.receipt))
        self.assertEqual(recovery.dispatch_retry(reload, scope), recovery.Retry("native-job", recovery.LARGE_MEMORY))
        with self.assertRaises(WebsiteAuthorityError) as caught:
            self.call(self.typed_failure(recovery.RESOURCE_FAILURE, run_id="memory-job"),
                op=reload, retry_payload=self.request_scope(run_id="memory-job"))
        self.assertTrue(caught.exception.hosted_verification_halted)
        self.assertTrue(recovery.halted(reload.receipt))
        self.assertEqual(reload.receipt[recovery.PUBLIC]["state"], "needs_attention")
        self.assertEqual(recovery.dispatch_retry(reload, scope).parent_run_id, "native-job")

    @override_settings(ARTICLES_HOSTED_VERIFIER_MEMORY_LARGE_ENABLED=True)
    def test_missing_or_malformed_evidence_keeps_the_old_failure(self):
        scope = self.request_scope()
        for outcome in (
            {"status": "failed", "run_id": "native-job"},
            self.typed_failure(recovery.RESOURCE_FAILURE, sha="d"*40),
            self.typed_failure(recovery.RESOURCE_FAILURE, candidate="d"*64),
            self.typed_failure(recovery.RESOURCE_FAILURE, stage="untrusted"),
            self.typed_failure(recovery.RESOURCE_FAILURE, diagnostic_sha256="not a digest"),
            self.typed_failure(recovery.RESOURCE_FAILURE, schema_version=True),
            self.typed_failure(recovery.RESOURCE_FAILURE, message="untrusted provider message"),
        ):
            op = SimpleNamespace(receipt={})
            with self.subTest(outcome=outcome):
                with self.assertRaises(WebsiteAuthorityError) as caught:
                    self.call(outcome, op=op, retry_payload=scope)
                self.assertEqual(caught.exception.code, recovery.GENERIC_FAILURE)
                self.assertFalse(caught.exception.retryable)
                self.assertFalse(op.receipt)

    @override_settings(ARTICLES_HOSTED_VERIFIER_MEMORY_LARGE_ENABLED=False)
    def test_unconfigured_capacity_cannot_schedule_a_different_job(self):
        op = SimpleNamespace(receipt={})
        with self.assertRaises(WebsiteAuthorityError) as caught:
            self.call(self.typed_failure(recovery.RESOURCE_FAILURE), op=op, retry_payload=self.request_scope())
        self.assertTrue(caught.exception.hosted_verification_halted)
        self.assertIsNone(recovery.dispatch_retry(op, self.request_scope()))

    @override_settings(ARTICLES_HOSTED_VERIFIER_MEMORY_LARGE_ENABLED=True)
    def test_a_retained_retry_refuses_drift_or_capacity_rollback(self):
        op = SimpleNamespace(receipt={})
        scope = self.request_scope()
        self.call(self.typed_failure(recovery.RESOURCE_FAILURE), op=op, retry_payload=scope)
        for moved in ({"expected_source_sha": "d"*40}, {"publishing_inputs_digest": "d"*64}):
            with self.subTest(moved=moved), self.assertRaises(WebsiteAuthorityError) as caught:
                recovery.dispatch_retry(op, {**scope, **moved})
            self.assertEqual(caught.exception.code, "website_source_changed")
        with override_settings(ARTICLES_HOSTED_VERIFIER_MEMORY_LARGE_ENABLED=False):
            with self.assertRaises(WebsiteAuthorityError) as caught:
                recovery.dispatch_retry(op, scope)
            self.assertTrue(caught.exception.retryable)

    def test_access_restoration_reserves_a_single_saved_goal_retry(self):
        op = SimpleNamespace(receipt={"setup_run_id": "setup-parent"}, payload={"requested_by_user_id": "9"})
        scope = self.request_scope()
        with self.assertRaises(WebsiteAuthorityError) as caught:
            self.call(self.typed_failure(recovery.ACCESS_FAILURE, stage="admission"), op=op, retry_payload=scope)
        self.assertEqual(caught.exception.user_action["id"], "authorize_github")
        self.assertEqual(op.receipt[recovery.PUBLIC]["state"], "awaiting_github")
        self.assertIsNone(recovery.dispatch_retry(op, scope))
        with self.assertRaises(WebsiteAuthorityError):
            recovery.resume_access(op, user=SimpleNamespace(pk=10))
        user = SimpleNamespace(pk=9)
        self.assertTrue(recovery.resume_access(op, user=user))
        self.assertFalse(recovery.resume_access(op, user=user))
        self.assertEqual(recovery.dispatch_retry(op, scope), recovery.Retry("native-job", None))
        self.assertEqual(op.receipt["setup_run_id"], "setup-parent")

    def test_terminal_callback_cannot_get_overwritten_by_running_or_different_failure(self):
        prior = self.typed_failure(recovery.GENERIC_FAILURE)
        child = SimpleNamespace(state="failed", receipt={"verification_failure": prior["failure"]}, refresh_from_db=Mock(), save=Mock())
        for unexpected in ({"status": "running", "run_id": "native-job"}, self.typed_failure(recovery.RESOURCE_FAILURE)):
            with self.subTest(unexpected=unexpected), self.assertRaises(WebsiteAuthorityError):
                self.call(unexpected, child=child, retry_payload=self.request_scope())
        child.save.assert_not_called()
        self.assertEqual(child.receipt["verification_failure"], prior["failure"])
