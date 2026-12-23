"""Private Articles recovery, using real database scopes and fake external boundaries."""
from copy import deepcopy
from datetime import timedelta
import json
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from . import article_recovery as recovery, article_recovery_checks as checks, article_roo_alerts as alerts
from . import tests_article_recovery_agents as peers
from . import tests_setup_delivery_unit as delivery
from . import website_goal as goals, website_setup_consent as consent
from .models import OrganizationContentConfig
from .repair_facts_contract import make_facts
from .website_connections import contract_for
from .website_contract import WebsiteAuthorityError
from .website_models import WebsiteConnectionOperation as Operation
from .website_operations import validate_operation


class DiagnosisTests(SimpleTestCase):
    def test_unknown_inputs_and_platform_problems_are_never_personal_tasks(self):
        for reason in ("private_boundary", "missing_platform_input", "unstable_render", "render_failed",
                       "candidate_failed", "unverified", "missing_route", "build_failed"):
            self.assertEqual(recovery.classify(make_facts(reason, evidence_digest="a"*64)), "platform")
        for reason, category in (("build_failed", "public_build"), ("startup_failed", "public_start"),
                ("route_conflict", "hosting_rules"), ("missing_route", "public_route"),
                ("missing_public_input", "public_data")):
            route = reason not in ("build_failed", "startup_failed")
            facts = make_facts(reason, evidence_digest="b"*64, role="listing" if route else "site",
                               device="mobile" if route else "none", inputs="complete", repair="exhausted")
            self.assertEqual(recovery.classify(facts), category)
            for change in ({"inputs": "unknown"}, {"repair": "unavailable"}, {"requires": "platform"},
                           {"subject": "candidate"}, {"evidence_digest": ""}, {"stage": "discovery"}):
                self.assertEqual(recovery.classify({**facts, **change}), "platform")

    def test_closed_request_shape(self):
        from .article_recovery_views import _validate
        from rest_framework.exceptions import ValidationError
        body = {"action": "check", "caseId": "a"*64, "revision": "b"*64, "idempotencyKey": str(uuid4())}
        _validate(body)
        for changes in ({"url": "external"}, {"action": []}, {"token": "token"}, {"action": "submit"},
                        {"idempotencyKey": "not-a-uuid"}, {"revision": 1}, {"command": "external"}):
            with self.assertRaises(ValidationError):
                _validate({**body, **changes})


JOURNEY_SETTINGS = dict(ARTICLES_RECOVERY_ENABLED=True, ARTICLES_RECOVERY_SEND_ENABLED=True,
    ARTICLES_RECOVERY_PROVIDERS=("openai-dot",), AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True,
    COMMUNITY_CHAT_RELAY_URL="wss://chat.example.invalid", CONTENT_FACTORY_URL="https://factory.example.invalid",
    CONTENT_FACTORY_API_KEY="synthetic", CONTENT_FACTORY_READ_ONLY=False, MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED=False,
    ROOT_URLCONF="community_chat.my_startup_urls", CONTENT_FACTORY_SETUP_DELIVERY_V1_APPLY_ENABLED=True,
    CONTENT_FACTORY_REPAIR_FACTS_V1_ENABLED=True, ROO_API_KEY="fixture-service-key",
    ARTICLES_RECOVERY_CHECK_ENABLED=True, ARTICLES_RECOVERY_SUPPORT_ENABLED=True,
    ARTICLES_RECOVERY_CONTINUE_ENABLED=True, ARTICLES_WEBSITE_EVENT_WAKES_ENABLED=True,
    ARTICLES_FAILURE_TAXONOMY_POLICY_ENABLED=True, ARTICLES_WEBSITE_GOAL_RUNNER_ENABLED=True,
    ARTICLES_SETUP_CONSENT_ENABLED=True, ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True,
    ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="")


@override_settings(**JOURNEY_SETTINGS)
class RecoveryJourneyTests(TestCase):
    mock_case = False
    get = peers.AgentOwnerTests.get
    post = peers.AgentOwnerTests.post
    request_body = peers.AgentOwnerTests.request_body

    def setUp(self):
        from workflow_runs.models import ContentFactoryRun
        from .website_failure_contract import classify_failure
        peers.AgentOwnerTests.setUp(self)
        self.site.site_url = "https://" + self.org.domain
        self.site.save(update_fields=["site_url"])
        self.config = OrganizationContentConfig.objects.create(organization=self.org, website_connection=self.site,
                                                               github_repo=self.site.github_repo)
        orgs = (str(self.org.pk),)
        self.enterContext(self.settings(CONTENT_FACTORY_SETUP_DELIVERY_ENROLLED_ORGANIZATIONS=orgs,
            ARTICLES_FAILURE_TAXONOMY_ENROLLED_ORGANIZATIONS=orgs, ARTICLES_WEBSITE_GOAL_ENROLLED_ORGANIZATIONS=orgs))
        self.original = (self._isolated_peer("recovery_original_fixture")
                         if self._testMethodName == "test_opt_in_cross_service_real_browser" else None)
        pin = self.original["source"] if self.original else "a"*40
        self.clock = timezone.now()
        self.parent = self.site.operations.create(generation=1, action="prepare", idempotency_key="prepare",
            state="needs_attention", payload={"company_id": str(self.company.pk), "attempt": 2,
            "requested_by_user_id": str(self.owner.pk), "user_clicks": 1})
        goal = goals.new_goal(str(self.parent.pk), goals.scope_for(self.site, self.company.pk), now=self.clock)
        goal["consent"] = consent.seal(goal, {"version": 1, "publish_mode": "review", "page_policy": "explicit",
            "page_mode": "existing", "page_route": "/blog", "ci_mode": "hosted",
            "billing": {"policy": "reserved", "expected_points": 0, "accepted": True}}, user_id=self.owner.pk, now=self.clock)
        goal["current_source_sha"] = pin
        goal["budget_used"] = {"active_seconds": 11, "model_cost": 2}
        goal["attempts_by_class"]["repairable"] = 1
        self.parent.receipt = {"goal": goal, "status": "needs_attention", "setup_run_id": "setup-1",
            "child_run_id": "setup-1", "retryable": False, "setup_dispatch_run_ids": ["setup-1"]}
        self.parent.save()
        self.event = delivery.envelope(status="failed", version=2)
        scope = self.event["scope"]
        scope.update(**contract_for(self.site), expected_source_sha=pin)
        scope.pop("app_root")
        request = {**scope, "app_root": "", "setup_delivery_v1": {"schema_version": 1}, "repair_facts_v1": {"version": 1}}
        self.workflow = self.site.operations.create(pk=scope["operation_id"], generation=1, action="workflow",
            state="running", idempotency_key="workflow", payload={"attempt": 1, "workflow": "article_system_setup",
                "client_request_id": "dispatch-1", "run_id": "setup-1", "setup_delivery_v1": {"schema_version": 1},
                "setup_delivery_scope": deepcopy(scope), "setup_delivery_request": deepcopy(request)})
        self.run = ContentFactoryRun.objects.create(organization=self.org, run_id="setup-1", workflow="article_system_setup",
            domain=self.org.domain, github_repo=self.site.github_repo, run_request=request, status="running")
        projection = self.event["body"]["state_projection"]
        projection["failure"] = classify_failure("DIRECTORY_BUILD_BASELINE_FAILED", "verify_directory_build")
        projection["result"]["repair_facts_v1"] = make_facts("build_failed", evidence_digest="c"*64,
                                                               inputs="complete", repair="out_of_scope")
        if self.original:
            projection["result"]["repair_facts_v1"] = self.original["result"]["repair_facts_v1"]
        self.event = delivery.signed(self.event)
        self.assertEqual(self.callback()["disposition"], "applied")
        self.run.refresh_from_db()
        self.enterContext(patch("content_factory.website_rollout.repository_write_policy", return_value={"allowed": True, "mode": "all"}))
        self.enterContext(patch("content_factory.website_setup_restart.repository_write_policy", return_value={"allowed": True}))
        self.enterContext(patch("content_factory.website_wakeups.submit_operation", return_value=False))
        self.read = self.enterContext(patch.object(checks, "read_head", return_value="b"*40))
        self.compare = self.enterContext(patch.object(checks, "compare_sources", return_value={
            "status": "ahead", "merge_base_commit": {"sha": pin}, "files": [{"filename": "build.cjs" if self.original else "src/start.ts"}]}))
        self.original_post = checks._post
        self.verify_original = self.enterContext(patch.object(checks, "_post", side_effect=self.proof))

    def callback(self):
        request = APIRequestFactory().post("/api/content-factory/callback", self.event, format="json",
                                           HTTP_X_API_KEY="fixture-service-key")
        reply = delivery.service_views.ContentFactoryCallbackView.as_view()(request)
        self.assertEqual(reply.status_code, 200, reply.data)
        return reply.data

    def proof(self, job, case, sha):
        data = checks._body(job, case, sha)
        contract = {**data, "expected_source_sha": sha}
        from .website_views import WebsiteConnectionAuthorizeView
        params = {k: contract[k] for k in ("website_connection_id", "connection_generation", "repository_id",
            "github_repo", "domain", "operation_id", "operation_attempt", "deletion_epoch", "expected_source_sha")}
        params["action"] = "read"
        self.assertEqual(validate_operation(case["site"], params, recovery_read=True).pk, job.pk)
        with self.assertRaises(WebsiteAuthorityError):
            validate_operation(case["site"], params)
        request = APIRequestFactory().get("/worker-check/", {**params, "action": "read"}, HTTP_X_API_KEY="fixture-service-key")
        response = WebsiteConnectionAuthorizeView.as_view()(request)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["article_recheck_binding"], recovery.digest(data))
        self.assertEqual(response.data["permission_mode"], "read")
        if getattr(self, "peer", None):
            return self.peer(data, case["run"].run_request, response.data)
        return {"version": 1, "binding": recovery.digest(data), "source_sha": sha, "copies": 2,
                "devices": ["desktop", "mobile"], "inputs": "1"*64, "evidence": "2"*64,
                "check": "verified", "network": "none"}

    def action(self, name, card=None):
        card = card or self.get()
        return {"caseId": card["id"], "revision": card["revision"], "idempotencyKey": str(uuid4()), "action": name}

    def check(self, expected):
        body = self.action("check")
        for _ in range(2):
            response = self.post(body)
            self.assertEqual(response.status_code, 200, response.content[:160])
        job = self.site.operations.get(action=checks.ACTION)
        self.assertEqual(checks.advance(job.pk), "ac_" + expected)
        self.assertEqual(checks.advance(job.pk), "skipped")
        job.refresh_from_db()
        return job

    def test_callback_to_private_send_to_no_webhook_verification_and_once_only_handback(self):
        self.assertEqual(self.callback()["disposition"], "duplicate")
        original = deepcopy(self.parent.receipt)
        panel = self.get()
        self.assertEqual(panel["category"], "public_build")
        self.assertIn("without our article changes", panel["body"])
        self.assertIn("first compiler error", panel["detail"])
        self.assertTrue(panel["check"]["canCheck"])
        self.assertEqual(self.post(self.request_body(panel)).status_code, 200)
        self.send_dm.assert_called_once()
        self.assertEqual(self.get()["check"]["state"], "idle")
        job = self.check("verified")
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.receipt, original)
        self.assertFalse(self.site.scan_snapshots.exists())
        self.assertTrue(self.get()["check"]["canContinue"])
        resume = self.action("continue")
        for _ in range(2):
            result = self.post(resume)
            self.assertEqual(result.status_code, 200, result.content[:190])
            self.assertIsNone(result.json()["case"])
        job.refresh_from_db()
        self.assertEqual(job.state, "ac_consumed")
        after = self.site.operations.filter(action="prepare").exclude(pk=self.parent.pk).get()
        self.assertEqual(after.state, "pending")
        self.assertEqual(after.receipt["goal"]["budget_used"], original["goal"]["budget_used"])
        self.assertEqual(after.receipt["goal"]["attempts_by_class"], original["goal"]["attempts_by_class"])
        self.assertTrue(consent.valid(after.receipt["goal"]))
        self.assertEqual(after.receipt["setup_dispatch_run_ids"], ["setup-1"])
        self.assertEqual(after.receipt["goal"]["current_source_sha"], "b"*40)
        self.assertEqual(after.receipt["goal"]["consent"]["accepted_at"], original["goal"]["consent"]["accepted_at"])
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.receipt, original)
        self.verify_original.assert_called_once()

    def _preview_selection(self):
        goal = self.parent.receipt["goal"]
        values = {**goal["consent"]["answers"],
                  "billing": {"policy": "deferred", "accepted": False, "expected_points": 0}}
        goal["consent"] = consent.seal(goal, values, user_id=self.owner.pk, now=self.clock)
        self.parent.payload["article_preview"] = {
            "version": 1, "mode": "existing", "route": "/blog", "source_sha": "a"*40}
        self.parent.save()
        self.run.run_request["article_preview_required"] = True
        self.run.save(update_fields=["run_request"])

    def test_verified_continue_repins_only_the_selected_preview_and_rechecks_the_new_inventory(self):
        from types import SimpleNamespace
        from .website_prepare import _owner_request
        self._preview_selection()
        original = deepcopy(self.parent.payload)
        self.check("verified")
        body = self.action("continue")
        for _ in range(2):
            self.assertEqual(self.post(body).status_code, 200)
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.payload, original)
        next_op = self.site.operations.filter(action="prepare").exclude(pk=self.parent.pk).get()
        self.assertEqual(next_op.payload["article_preview"], {**original["article_preview"], "source_sha": "b"*40})
        before, after = self.parent.receipt["goal"], next_op.receipt["goal"]
        self.assertTrue(consent.valid(after))
        self.assertEqual(after["consent"]["answers"], before["consent"]["answers"])
        self.assertEqual(after["budget_used"], before["budget_used"])
        self.assertEqual(after["target"], "ready")
        self.assertNotIn("first_article_billing", next_op.receipt)
        self.config.refresh_from_db()
        context = SimpleNamespace(company=self.company, organization=self.org)
        def dispatch(sha, route):
            inventory = {"complete": True, "sourceSha": sha,
                         "resolution": {"existence_state": "confirmed", "listing_surface": {"route": route}}}
            return _owner_request(next_op, context, self.config, "setup", user=self.owner,
                                  journey={"discovery": inventory}).data
        for sha, route in (("a"*40, "/blog"), ("b"*40, "/other"), ("c"*40, "/blog")):
            with self.subTest(sha=sha, route=route), self.assertRaises(WebsiteAuthorityError):
                dispatch(sha, route)
        request = dispatch("b"*40, "/blog")
        self.assertIs(request["article_preview_required"], True)
        self.assertEqual(request["expected_source_sha"], "b"*40)
        self.assertEqual(request["article_surface_url"], "/blog")

    def test_changed_preview_selection_blocks_verified_handoff_without_consuming_it(self):
        self._preview_selection()
        job = self.check("verified")
        body = self.action("continue")
        original = self.parent.payload["article_preview"]
        for change in ({"source_sha": "b"*40}, {"route": "/other"}, {"mode": "none"}, {"version": True}, None):
            with self.subTest(change=change):
                if change is None:
                    self.parent.payload.pop("article_preview")
                else:
                    self.parent.payload["article_preview"] = {**original, **change}
                self.parent.save()
                self.assertFalse(self.get()["check"]["canContinue"])
                self.assertEqual(self.post(body).status_code, 409)
                self.assertEqual(self.site.operations.filter(action="prepare").count(), 1)
                job.refresh_from_db()
                self.assertEqual(job.state, "ac_verified")

    def test_diagnosis_without_qualified_verifier_cannot_offer_or_schedule_checks(self):
        case = recovery.selected(self.company, self.owner)
        self.assertTrue(checks.status(case)["canCheck"])
        for category in ("public_start", "public_data", "hosting_rules", "public_route", "platform", "unknown"):
            candidate = {**case, "category": category}
            status = checks.status(candidate)
            self.assertFalse(status["canCheck"])
            self.assertFalse(status["canContinue"])
            with self.assertRaises(checks.Changed):
                checks.request_check(lambda **kwargs: candidate, str(uuid4()))
        self.assertFalse(self.site.operations.filter(action=checks.ACTION).exists())

    def test_unchanged_head_and_missing_provider_cannot_trigger_verification(self):
        self.read.return_value = "a"*40
        self.check("unchanged")
        self.verify_original.assert_not_called()
        self.compare.assert_not_called()
        self.assertEqual(self.post(self.action("continue")).status_code, 409)

    def test_uncertain_remote_never_replayed(self):
        self.verify_original.side_effect = TimeoutError
        self.check("unknown")
        self.assertFalse(self.get()["check"]["canCheck"])
        self.assertEqual(self.post(self.action("check")).status_code, 409)

    def test_changed_execution_or_member_and_pending_repair_supersede_actions(self):
        original = self.get()
        self.assertIsNotNone(original)
        for status in ("running", "completed", "cancelled", "needs_user"):
            Operation.objects.filter(pk=self.parent.pk).update(state=status)
            self.assertIsNone(self.get())
        Operation.objects.filter(pk=self.parent.pk).update(state="needs_attention")
        for field in ("child_resume_pending", "remote_outcome_unknown", "retryable"):
            Operation.objects.filter(pk=self.parent.pk).update(receipt={**self.parent.receipt, field: True})
            self.assertIsNone(self.get())
        Operation.objects.filter(pk=self.parent.pk).update(receipt=self.parent.receipt)
        self.run.result["state_version"] += 1
        self.run.save(update_fields=["result"])
        self.assertIsNone(self.get())
        self.assertEqual(self.post(self.request_body(original)).status_code, 409)
        self.send_dm.assert_not_called()

    def _isolated_peer(self, script, payload=None):
        import os
        from pathlib import Path
        import subprocess
        if os.environ.get("RUN_ARTICLE_RECOVERY_BROWSER_TESTS") != "1":
            self.skipTest("Requires disposable Content Factory and the offline verifier image")
        root = Path(os.environ["RECOVERY_CF_BACKEND"]).resolve()
        assert not (root / ".env").exists() and not (root.parent / ".env").exists()
        child_env = {k: os.environ[k] for k in ("CONTENT_FACTORY_SANDBOX_DOCKER_SOCKET", "CONTENT_FACTORY_SANDBOX_IMAGE",
                                                "RUN_ARTICLE_RECOVERY_BROWSER_TESTS", "HOME")}
        child_env.update(CONTENT_FACTORY_SANDBOX_REGISTRY_EGRESS="0", CONTENT_FACTORY_FORCE_ISOLATED_EXECUTION="1",
                         CONTENT_FACTORY_ARTICLE_RECOVERY_CHECK="1", PATH="/usr/bin:/bin:/usr/sbin:/sbin",
                         PYTHONPATH=str(root), APP_ENV="local")
        text = subprocess.check_output([os.environ["RECOVERY_CF_PYTHON"], "-B", f"tests/{script}.py"],
            cwd=root, input=json.dumps(payload), text=True, env=child_env, timeout=280)
        return json.loads(text.strip().splitlines()[-1])

    def test_opt_in_cross_service_real_browser(self):
        messages = []

        def peer(body, request, reply):
            proof = self._isolated_peer("recovery_http_fixture", {"body": body, "request": request,
                "reply": reply, "original": self.original["result"], "variant": "linked" if messages else "broken"})
            messages.append(proof)
            return proof

        self.peer = peer
        self.assertEqual(self.post(self.request_body(self.get())).status_code, 200)
        job = self.check("failed")
        self.assertFalse(self.get()["check"]["canContinue"])
        Operation.objects.filter(pk=job.pk).update(updated_at=timezone.now()-timedelta(minutes=1))
        self.read.return_value = "d"*40
        self.assertEqual(self.post(self.action("check")).status_code, 200)
        new = Operation.objects.filter(action=checks.ACTION).exclude(pk=job.pk).get()
        self.assertEqual(checks.advance(new.pk), "ac_verified")
        self.assertEqual(messages[1]["devices"], ["desktop", "mobile"])
        self.assertEqual(messages[1]["copies"], 2)
        self.assertEqual(self.post(self.action("continue")).status_code, 200)
        self.assertIsNone(self.get())
        self.send_dm.assert_called_once()

        def preview(scope):
            return self._isolated_peer("recovery_preview_fixture", {"scope": scope, "domain": self.org.domain})

        self.reopen_review(preview)

    def test_reopen_requires_new_approved_scope_and_current_rendered_revision(self):
        self.check("verified")
        self.assertEqual(self.post(self.action("continue")).status_code, 200)
        self.reopen_review()

    def reopen_review(self, renderer=None):
        """Model output is a separate fixture. No worker-generated approval, merge or publication."""
        from base64 import b64decode, b64encode
        from hashlib import sha256
        from unittest.mock import MagicMock
        from django.test import Client
        from workflow_runs.models import ContentFactoryRun
        from . import website_setup_preview as visual, website_setup_preview_views as assets
        from .tests_website_setup_preview_unit import preview

        job = self.site.operations.get(action=checks.ACTION, state="ac_consumed")
        successor = self.site.operations.get(pk=job.payload["successor"], action="prepare")
        self.assertEqual(successor.receipt["current_step"], "scan")
        source = successor.receipt["goal"]["current_source_sha"]
        self.assertEqual(source, job.payload["sha"])
        binding = contract_for(self.site)
        scope = {k: binding[k] for k in visual.SCOPED_FIELDS if k != "run_id"}
        scope.update(run_id="setup-recovery-2", source_sha=source, candidate_sha="e"*40)
        if renderer:
            captures = renderer(scope)
        else:
            # Cheap byte-level control for the normal suite. The opt-in run
            # replaces this branch with actual offline Chromium captures.
            record = preview(**scope)
            from struct import pack
            png = assets.PNG_SIGNATURE + pack(">I4sII", 13, b"IHDR", 32, 48) + bytes(9)
            captures = {"preview": record, "images": {}}
            for name in ("directory", "example"):
                for viewport in visual.VIEWPORTS:
                    ref = record[name][viewport]
                    ref["sha256"] = sha256(png).hexdigest()
                    captures["images"][ref["artifact_id"]] = b64encode(png).decode()
        record = captures["preview"]
        self.assertEqual(record["kind"], "exact")
        run = ContentFactoryRun.objects.create(organization=self.org, run_id=scope["run_id"],
            workflow="article_system_setup", domain=self.org.domain, github_repo=self.site.github_repo,
            status="awaiting_approval", approval_state="approval_required",
            run_request={**binding, "expected_source_sha": source},
            result={"source_sha": source, "branch_commit_sha": scope["candidate_sha"]})
        assets._save_recovery(run, self.org, {"run_id": run.run_id, "generation": 1,
                                              "state_version": 2, visual.KEY: record})
        run.refresh_from_db()
        projected = visual.founder_preview(run, self.org)
        self.assertTrue(projected["approval_eligible"])
        from .article_recovery_metrics import current_exact_reviews
        self.assertEqual(current_exact_reviews(), 0)
        # Simulate a normal workflow arriving at its owner-review checkpoint.
        successor.state = "needs_user"
        successor.next_attempt_at = None
        successor.receipt = {**successor.receipt, "setup_run_id": run.run_id, "status": "needs_user",
                             "user_action": {"id": "review_setup", "run_id": run.run_id}}
        successor.save()
        self.assertEqual(current_exact_reviews(), 1)
        with self.assertRaises(WebsiteAuthorityError):
            visual.require_reviewed_revision(run, self.org, "f"*64)
        with self.settings(ROOT_URLCONF="founder_tools.my_startup.urls"), patch.object(assets.http_client, "get") as remote:
            for _ in range(2):
                client = Client()
                for name in ("directory", "example"):
                    for viewport in visual.VIEWPORTS:
                        ref = record[name][viewport]
                        image = b64decode(captures["images"][ref["artifact_id"]], validate=True)
                        self.assertEqual(sha256(image).hexdigest(), ref["sha256"])
                        url = (f"/vibe-marketing/runs/{run.run_id}/setup-preview/"
                               f"{record['revision']}/{ref['artifact_id']}?company_id={self.company.pk}")
                        response = MagicMock(status_code=200, headers={"Content-Type": "image/png"})
                        response.iter_content.return_value = [image]
                        remote.return_value.__enter__.return_value = response
                        opened = client.get(url, **self.headers[0])
                        self.assertEqual(opened.status_code, 200, opened.content[:100])
                        self.assertEqual(opened["Cache-Control"], "private, no-store")
                        self.assertEqual(opened.content, image)
            self.assertEqual(remote.call_count, 8)
            self.assertEqual(client.get(url.replace(record["revision"], "f"*64), **self.headers[0]).status_code, 404)
            self.assertEqual(remote.call_count, 8)
        run.refresh_from_db()
        self.assertNotIn(visual.APPROVED, run.result)
        self.assertEqual(run.approval_state, "approval_required")
        self.assertFalse(self.site.repository_mutations.exists())
        run.result["branch_commit_sha"] = "f"*40
        run.save(update_fields=["result"])
        self.assertEqual(current_exact_reviews(), 0)
        self.assertIsNone(visual.founder_preview(run, self.org))
        if renderer:
            # Optional, synthetic-only interop fixture. Require a new user-private
            # file. No session, credentials, customer site or real draft.
            import os
            from pathlib import Path
            if directory := os.environ.get("ARTICLE_RECOVERY_FIXTURE_DIR"):
                path = Path(directory) / "recovery-preview.json"
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w") as handle:
                    json.dump({"preview": projected, "images": captures["images"]}, handle)

    def test_webhook_records_source_once_without_waking_prepare_or_starting_scan(self):
        from .website_reconciliation import handle_website_github_event
        from .website_wakeups import queue_wake
        from .website_prepare_sticky_stop import check_source_scan, ScanHeld
        initial = self.get()
        event = {"repository": {"id": self.site.repository_id, "full_name": self.site.github_repo},
                 "ref": "refs/heads/release", "after": "b"*40}
        with patch("content_factory.website_source_carry.carry_decision", return_value={"carry": False}):
            for _ in range(2):
                handle_website_github_event("push", event)
        self.assertIsNone(queue_wake(self.site.pk, signal={"success": True, "milestone": "live"}))
        self.site.refresh_from_db()
        self.assertEqual(self.site.configuration_version, 2)
        panel = self.get()
        self.assertEqual(initial["id"], panel["id"])
        self.assertNotEqual(initial["revision"], panel["revision"])
        self.assertFalse(panel["agents"])
        self.assertEqual(self.post(self.request_body(initial)).status_code, 409)
        self.assertEqual(self.site.operations.filter(action="prepare").count(), 1)
        self.assertFalse(self.site.operations.filter(action="source-reverify").exists())
        row = Operation(connection=self.site, action="source-reverify", payload={"source_sha": "b"*40})
        with self.assertRaises(ScanHeld):
            check_source_scan(self.site, row, now=timezone.now())
        self.check("verified")
        self.assertTrue(self.get()["check"]["canContinue"])
        self.assertEqual(self.post(self.action("continue")).status_code, 200)
        self.assertEqual(self.site.operations.filter(action="prepare").count(), 2)

    def push(self):
        from .website_reconciliation import handle_website_github_event
        event = {"repository": {"id": self.site.repository_id, "full_name": self.site.github_repo},
                 "ref": "refs/heads/release", "after": "b"*40}
        with patch("content_factory.website_source_carry.carry_decision", return_value={"carry": False}):
            handle_website_github_event("push", event)
        self.site.refresh_from_db()

    def repeat_after_push(self, job):
        self.assertFalse(self.get()["check"]["canContinue"])
        self.assertTrue(self.get()["check"]["canCheck"])
        Operation.objects.filter(pk=job.pk).update(updated_at=timezone.now()-timedelta(minutes=1))
        self.assertEqual(self.post(self.action("check")).status_code, 200)
        newer = self.site.operations.filter(action=checks.ACTION).exclude(pk=job.pk).get()
        self.assertEqual(checks.advance(newer.pk), "ac_verified")
        newer.refresh_from_db()
        self.assertNotEqual(job.payload["binding"], newer.payload["binding"])
        self.assertEqual(self.verify_original.call_count, 2)
        self.assertTrue(self.get()["check"]["canContinue"])
        self.assertFalse(self.get()["check"]["canCheck"])

    def test_matching_push_during_proof_needs_new_proof_and_releases_read(self):
        def interrupt(*args):
            result = self.proof(*args)
            self.push()
            return result
        self.verify_original.side_effect = interrupt
        with patch("content_factory.website_tokens.revoke_generation_tokens") as revoke:
            with self.captureOnCommitCallbacks(execute=True):
                job = self.check("stale")
            revoke.assert_called_once_with(self.site.pk, f"operation:{job.pk}")
        self.verify_original.side_effect = self.proof
        self.repeat_after_push(job)

    def test_matching_push_immediately_after_proof_does_not_strand_founder(self):
        job = self.check("verified")
        self.push()
        self.repeat_after_push(job)

    def test_push_does_not_unlock_an_unknown_verification(self):
        self.verify_original.side_effect = TimeoutError
        self.check("unknown")
        self.push()
        self.assertFalse(self.get()["check"]["canCheck"])
        self.assertFalse(self.get()["check"]["canContinue"])

    def test_wake_queued_before_proof_cannot_spin_or_execute_after_rollback(self):
        from .website_wakeups import advance_wake
        self.assertFalse(checks.holds_push(self.site, self.parent))
        wake = self.site.operations.create(generation=1, action="goal-wake", state="pending",
            idempotency_key="queued", next_attempt_at=timezone.now(),
            payload={"prepare_operation_id": str(self.parent.pk), "signal": {"milestone": "live", "success": True}})
        self.push()
        self.assertTrue(checks.holds_push(self.site, self.parent))
        self.assertEqual(advance_wake(wake.pk), "cancelled")
        wake.refresh_from_db()
        self.assertIsNone(wake.next_attempt_at)
        self.assertTrue(wake.receipt["held_by_recovery"])
        self.assertIsNone(advance_wake(wake.pk))
        with self.settings(ARTICLES_RECOVERY_CONTINUE_ENABLED=False):
            self.assertFalse(checks.holds_push(self.site, self.parent))
            self.assertIsNone(advance_wake(wake.pk))
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.state, "needs_attention")

    def test_worker_is_published_once_and_polled_without_remote_retries(self):
        from types import SimpleNamespace
        from integrations import http_client
        from . import vibe_marketing_views as views
        def response(status, data=None):
            return SimpleNamespace(status_code=status, json=lambda: data)
        def peer(job, case, sha):
            with patch.object(http_client, "post") as post, patch.object(checks.time, "sleep"), \
                    patch.object(views, "_content_factory_remote_config",
                                 return_value={"enabled": True, "base_url": "https://peer.invalid"}), \
                    patch.object(views, "_content_factory_headers", return_value={}):
                post.side_effect = [response(202), response(202), response(200, self.proof(job, case, sha))]
                result = self.original_post(job, case, sha)
                url = "https://peer.invalid/api/runs/setup-1/verify-original"
                self.assertEqual([c.args[0] for c in post.call_args_list], [url, url+"/status", url+"/status"])
                for call in post.call_args_list:
                    self.assertFalse(call.kwargs["allow_redirects"])
                    self.assertEqual(recovery.digest(call.kwargs["json"]), job.payload["binding"])
                for status, data, expected in ((409, {"check": "failed"}, {}), (412, {"check": "unavailable"}, None)):
                    post.side_effect = [response(status, data)]
                    self.assertEqual(self.original_post(job, case, sha), expected)
                for unexpected in (response(409, {}), response(200, {}), response(503)):
                    post.side_effect = [unexpected]
                    with self.assertRaises(ValueError):
                        self.original_post(job, case, sha)
                return result
        self.verify_original.side_effect = peer
        self.check("verified")

    def test_unsupported_inputs_private_hold_and_billing_never_rebook(self):
        job = self.check("verified")
        original = deepcopy(self.parent.receipt)
        with self.settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=False):
            self.assertFalse(self.get()["check"]["canContinue"])
            self.assertEqual(self.post(self.action("continue")).status_code, 409)
        for blocked in ({"first_article_billing": {"status": "refunded"}},
                        {"first_article_billing": {"status": "reserved"}},
                        {"first_article_billing": {"status": "retained_after_draft"}},
                        {"first_article_billing_wait": {"status": "pending"}},
                        {"budget_stop_reason": "model_cost"}, {"setup_dispatch_run_ids": ["a", "b", "c"]},
                        {"goal": {**original["goal"], "cost_pending_run_ids": ["setup-1"]}},
                        {"goal": {**original["goal"], "budget_used": {"active_seconds": 7201, "model_cost": 1}}},
                        {"goal": {**original["goal"], "budget_used": {"active_seconds": 1, "model_cost": None}}},
                        {"goal": {**original["goal"], "target": "first_article_live"}}):
            with self.subTest(fields=list(blocked)):
                Operation.objects.filter(pk=self.parent.pk).update(receipt={**original, **blocked})
                self.assertFalse(self.get()["check"]["canContinue"])
                self.assertEqual(self.post(self.action("continue")).status_code, 409)
        Operation.objects.filter(pk=self.parent.pk).update(receipt=original)
        self.assertTrue(self.get()["check"]["canContinue"])
        Operation.objects.filter(pk=job.pk).update(updated_at=timezone.now()-timedelta(minutes=31))
        self.assertFalse(self.get()["check"]["canContinue"])
        self.assertTrue(self.get()["check"]["canCheck"])
        self.assertEqual(self.post(self.action("continue")).status_code, 409)
        self.assertEqual(self.site.operations.filter(action="prepare").count(), 1)
        self.assertFalse(self.site.operations.filter(action="goal-source-scope").exists())

    def test_intervening_source_configuration_drift_and_lease_expiry(self):
        self.verify_original.side_effect = lambda *args: {**self.proof(*args), "devices": ["desktop"]}
        self.check("unknown")
        self.assertFalse(self.get()["check"]["canContinue"])
        self.assertFalse(self.get()["check"]["canCheck"])

    def test_queued_push_before_worker_claim_blocks_prepare_and_needs_fresh_check(self):
        with patch("content_factory.website_wakeups.submit_operation", return_value=False) as saturated:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post(self.action("check")).status_code, 200)
            saturated.assert_called_once()
        job = self.site.operations.get(action=checks.ACTION)
        self.assertTrue(checks.holds_push(self.site, self.parent))
        self.push()
        self.assertTrue(checks.holds_push(self.site, self.parent))
        self.assertEqual(self.site.operations.filter(action="prepare").count(), 1)
        self.assertEqual(checks.advance(job.pk), "ac_stale")
        self.assertTrue(self.get()["check"]["canCheck"])
        self.verify_original.assert_not_called()
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.state, "needs_attention")

    def test_delayed_worker_holds_the_new_lease_through_its_deadline(self):
        self.assertEqual(self.post(self.action("check")).status_code, 200)
        job = self.site.operations.get(action=checks.ACTION)
        self.site.operations.filter(pk=job.pk).update(state="ac_verifying", attempts=1,
            created_at=timezone.now()-timedelta(minutes=8), next_attempt_at=timezone.now()+timedelta(minutes=2))
        self.assertTrue(checks.holds_push(self.site, self.parent))

    def test_queued_recheck_is_retired_on_flag_rollback(self):
        self.assertEqual(self.post(self.action("check")).status_code, 200)
        job = self.site.operations.get(action=checks.ACTION)
        with self.settings(ARTICLES_RECOVERY_CHECK_ENABLED=False):
            self.assertEqual(checks.sweep(), {"status": "completed", "submitted": 0, "expired": 1})
        job.refresh_from_db()
        self.assertEqual(job.state, "ac_stale")
        self.assertIsNone(job.next_attempt_at)
        self.assertEqual(checks.advance(job.pk), "skipped")
        self.verify_original.assert_not_called()

    def test_lost_lease_is_terminal_and_cannot_promote_late_evidence(self):
        self.assertEqual(self.post(self.action("check")).status_code, 200)
        job = self.site.operations.get(action=checks.ACTION)
        self.site.operations.filter(pk=job.pk).update(state="ac_verifying", attempts=1,
                                                     next_attempt_at=timezone.now()-timedelta(minutes=1))
        with patch("content_factory.website_tokens.revoke_generation_tokens") as revoke:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(checks.sweep()["expired"], 1)
                self.assertEqual(checks.sweep()["expired"], 0)
            revoke.assert_called_once_with(self.site.pk, f"operation:{job.pk}")
        self.assertEqual(checks.advance(job.pk), "skipped")
        self.assertFalse(self.get()["check"]["canCheck"])
        self.assertEqual(self.get()["check"]["state"], "unknown")
        self.verify_original.assert_not_called()

    def test_no_relevant_change_no_model_or_broker_dispatch(self):
        self.compare.return_value["files"] = [{"filename": "docs/tutorial.md"}]
        self.check("unrelated")
        self.verify_original.assert_not_called()
        case = recovery.selected(self.company, self.owner)
        for changed in ({"status": "diverged"}, {"merge_base_commit": {"sha": "d"*40}},
                        {"files": [{"filename": "docs/other.ts"}]}, {"files": [{"filename": "../src/app.ts"}]},
                        {"files": [{"filename": "src/app.ts"}]*300}):
            self.assertFalse(checks._relevant({**self.compare.return_value, **changed}, case))

    def test_newer_review_prompts_and_changed_membership_fence_old_case(self):
        from workflow_runs.models import ContentFactoryRun
        panel = self.get()
        for invalid in ({"prompt": {"action": "review_setup"}}, {"prompt": "retry"},
                        {"user_action": {"id": "select_page"}}, {"review_setup_run_id": "other"},
                        {"setup_run_id": "other"}, {"user_action": "bad"}):
            Operation.objects.filter(pk=self.parent.pk).update(receipt={**self.parent.receipt, **invalid})
            self.assertIsNone(self.get())
        Operation.objects.filter(pk=self.parent.pk).update(receipt=self.parent.receipt)
        ContentFactoryRun.objects.create(organization=self.org, run_id="newer", workflow="article_system_setup",
            domain=self.org.domain, github_repo=self.site.github_repo, run_request=self.run.run_request,
            status="awaiting_approval")
        self.assertIsNone(self.get())
        self.assertEqual(self.post(self.request_body(panel)).status_code, 409)
        self.assertEqual(self.post(self.action("support", panel)).status_code, 409)
        self.send_dm.assert_not_called()

    def test_unverified_host_change_and_moved_head_withhold_continuation(self):
        self.check("verified")
        self.site.configuration_version += 1
        self.site.save(update_fields=["configuration_version"])
        self.assertFalse(self.get()["check"]["canCheck"])
        self.assertFalse(self.get()["agents"])
        self.assertFalse(self.get()["check"]["canContinue"])
        self.assertEqual(self.post(self.action("continue")).status_code, 409)

    @override_settings(CONTENT_FACTORY_ROO_ESCALATION_ACCOUNT_ID="501",
                       CONTENT_FACTORY_ROO_ESCALATION_SINCE="2020-01-01T00:00:00Z")
    def test_unreviewable_handoff_is_support_only_and_shares_the_same_automatic_receipt(self):
        from .website_content_files import settle_prepare
        from .website_operations import operation_summary

        self.enterContext(patch("content_factory.founder_test_orgs.is_test_org", return_value=False))
        stale = self.get()
        ladder = {"tier": "content_files", "outcome": "handoff_prepared", "counts_as_published": False}
        self.run.result = {"setup_ladder": ladder}
        self.run.save(update_fields=["result"])
        settle_prepare(self.parent, self.run, ladder, now=timezone.now())
        self.parent.save()
        panel = self.get()
        self.assertEqual(panel["category"], "platform")
        self.assertFalse(panel["agents"])
        self.assertFalse(panel["check"]["canContinue"])
        self.assertFalse(panel["check"]["canCheck"])
        self.assertIsNone(panel["reviewAt"])
        self.assertEqual(panel["support"], "available")
        self.assertNotIn("MLAI support reference", panel["detail"])
        self.assertFalse(self.site.operations.filter(action=alerts.ACTION).exists())
        self.assertEqual(self.post(self.action("support", stale)).status_code, 409)
        self.assertEqual(self.post(self.action("check", panel)).status_code, 409)
        self.assertEqual(self.post(self.action("continue", panel)).status_code, 409)
        self.assertEqual(self.post(self.request_body(stale)).status_code, 409)
        for _ in range(2):
            response = self.post(self.action("support", panel))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["case"]["support"], "requested")
        alerts.reserve_setup(self.parent)
        row = self.site.operations.get(action=alerts.ACTION)
        self.assertEqual(row.payload["kind"], "handoff")
        self.assertEqual(operation_summary(self.parent)["previewRecovery"]["state"], "queued")
        self.company.domain = self.org.domain
        self.company.save(update_fields=["domain"])
        with self.settings(ARTICLES_WEBSITE_STATUS_V1_ENABLED=True, VIBE_MARKETING_BOOTSTRAP_CACHE_SECONDS=60), \
                patch("content_factory.vibe_marketing_views._refresh_website_verification_for_page"):
            for view in ("summary", "full"):
                reply = self.client.get("/vibe-marketing/bootstrap/",
                    {"company_id": str(self.company.pk), "view": view}, **self.headers[0])
                self.assertEqual(reply.status_code, 200)
                data = reply.json()
                self.assertEqual(data["articleSetupExperience"], 2)
                self.assertTrue(data["articleRecoveryEnabled"])
                self.assertEqual(data["websiteJourney"]["operation"]["previewRecovery"],
                                 data["websiteStatus"]["previewRecovery"])
                self.assertEqual(data["websiteStatus"]["previewRecovery"]["state"], "queued")
                self.assertNotIn(row.idempotency_key, reply.content.decode())
        self.assertIn(row.idempotency_key[-12:], self.get()["detail"])
        self.send_dm.assert_not_called()
        row.state = "roo_unknown"
        row.save()
        self.assertEqual(self.get()["support"], "unavailable")
        self.assertEqual(self.post(self.action("support", panel)).status_code, 409)
        self.assertEqual(self.site.operations.filter(action=alerts.ACTION).count(), 1)

    @override_settings(CONTENT_FACTORY_ROO_ESCALATION_ACCOUNT_ID="501",
                       CONTENT_FACTORY_ROO_ESCALATION_SINCE="2020-01-01T00:00:00Z",
                       COMMUNITY_CHAT_RELAY_URL="wss://chat.mlai.au",
                       COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="T0000000000",
                       COMMUNITY_CHAT_ROO_SLACK_USER_ID="U0000000001")
    def test_private_roo_support_requires_a_received_ack_and_preserves_deadline(self):
        from .website_operations import operation_summary
        from unittest.mock import Mock
        from . import article_recovery_metrics as metrics
        from agent_runtime.models import AgentEvent
        self.enterContext(patch("content_factory.founder_test_orgs.is_test_org", return_value=False))
        self.enterContext(patch.object(alerts, "_recipient", return_value="U0000000002"))
        client = Mock()
        client.auth_test.return_value = {"ok": True, "user_id": "U0000000001", "team_id": "T0000000000"}
        client.conversations_open.return_value = {"ok": True, "channel": {
            "user": "U0000000002", "id": "D0000000000", "is_im": True}}
        client.chat_postMessage.return_value = {"channel": "D0000000000", "ts": "1700000001.0001", "ok": True}
        self.enterContext(patch.object(alerts, "_client", return_value=client))
        metrics.observe_stop(self.parent.pk)
        metrics.observe_stop(self.parent.pk)
        deadline = self.get()["reviewAt"]
        for _ in range(2):
            response = self.post(self.action("support"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["case"]["support"], "requested")
        self.assertEqual(self.site.operations.filter(action="goal-alert").count(), 1)
        self.parent.refresh_from_db()
        self.assertEqual(operation_summary(self.parent)["previewRecovery"]["state"], "queued")
        self.assertEqual(alerts.sweep(timezone.now() + timedelta(seconds=1)), {"roo_sent": 1})
        client.chat_postMessage.assert_called_once()
        self.assertEqual(self.get()["support"], "acknowledged")
        reference = self.site.operations.get(action="goal-alert").idempotency_key[-12:]
        self.assertEqual(operation_summary(self.parent)["previewRecovery"],
                         {"state": "acknowledged", "reference": reference, "runId": self.run.run_id})
        self.assertIn(reference, self.get()["detail"])
        self.assertIn(reference, client.chat_postMessage.call_args.kwargs["text"])
        self.assertEqual(self.get()["reviewAt"], deadline)
        self.assertIsNone(deadline)
        self.assertNotIn(self.site.github_repo, str(client.chat_postMessage.call_args))
        rows = AgentEvent.objects.filter(source=metrics.SOURCE)
        report = metrics.summarize(rows.values_list("payload", flat=True))
        self.assertEqual(report["eligible_goals"], 1)
        self.assertEqual(report["help_requested"], 1)
        self.assertIsNone(report["rendered_review"])
        self.assertNotIn(self.site.github_repo, json.dumps(list(rows.values_list("payload", flat=True))))
        self.assertEqual(metrics.purge(self.site.pk), 2)

    def test_active_staff_hold_is_optional_and_never_reopened_by_a_check(self):
        from .website_staff_fixing import KEY
        hold = {"since": self.clock.isoformat(), "deadline_at": (self.clock+timedelta(days=7)).isoformat(),
                "run_id": "setup-1", "exit": None}
        self.parent.receipt.update(status="staff_fixing", hold_owner="staff")
        self.parent.receipt[KEY] = hold
        self.parent.save(update_fields=["receipt"])
        self.assertTrue(self.get()["optional"])
        self.check("verified")
        self.assertFalse(self.get()["check"]["canContinue"])
        self.assertEqual(self.post(self.action("continue")).status_code, 409)
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.receipt[KEY], hold)


@override_settings(**JOURNEY_SETTINGS)
@skipUnlessDBFeature("has_select_for_update")
class RecoveryConcurrencyTests(TransactionTestCase):
    """Independent DB connections and idempotency keys contend for one founder action."""
    mock_case = False
    setUp = RecoveryJourneyTests.setUp
    get = RecoveryJourneyTests.get
    post = RecoveryJourneyTests.post
    request_body = RecoveryJourneyTests.request_body
    action = RecoveryJourneyTests.action
    callback = RecoveryJourneyTests.callback
    proof = RecoveryJourneyTests.proof

    def test_four_way_owner_and_worker_races(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connections
        from django.test import Client

        def race(fn):
            barrier = Barrier(4)

            def execute():
                try:
                    barrier.wait(timeout=10)
                    return fn()
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(execute) for _ in range(4)]
                return [future.result(timeout=30) for future in futures]

        def taps(data):
            def click():
                payload = {**data, "idempotencyKey": str(uuid4())}
                return Client().post(self.path, data=json.dumps(payload), content_type="application/json",
                                     **self.headers[0]).status_code
            results = race(click)
            self.assertTrue(set(results) <= {200, 409})
            self.assertIn(200, results)
            return results

        taps(self.request_body(self.get()))
        self.send_dm.assert_called_once()
        self.assertEqual(taps(self.action("check")).count(200), 1)
        job = self.site.operations.get(action=checks.ACTION)
        self.assertCountEqual(race(lambda: checks.advance(job.pk)), ["ac_verified"] + ["skipped"]*3)
        self.verify_original.assert_called_once()
        self.assertEqual(taps(self.action("continue")).count(200), 1)
        self.assertEqual(self.site.operations.filter(action="prepare").count(), 2)
        self.assertEqual(self.site.operations.filter(action=checks.ACTION, state="ac_consumed").count(), 1)
