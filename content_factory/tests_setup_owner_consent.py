"""The owner's setup approval survives a lost Content Factory answer, and Publish can always use it.

mlai.au, 10 Dec 2026: the owner pressed "Add to my website". Content Factory
opened the pull request in 18.8 seconds, the backend stopped waiting at 15,
answered 502 and discarded the approval. Every later Publish was refused with
``website_owner_review_required`` and the review step was already closed.

These tests hold the three rules that remove that dead end:

1. The approved preview is saved before Content Factory is called.
2. An answer that never arrived is "in progress", never a refusal.
3. Publish, pressed by the owner on the current preview, is itself consent.
"""
import sys
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from founder_tools.services import FounderCompanyContext
from workflow_runs.models import ContentFactoryRun

from . import vibe_marketing_views as views
from . import website_setup_preview as visual
from .founder_journey_cohort import read_marker
from .founder_journey_testing import ALL_P1_FLAGS_ON, _connect, make_new_journey_org
from .tests_setup_owner_click_hooks import MarkerWritingStub, deterministic_run
from .website_connections import contract_for
from .website_setup_merge_policy import REVIEW_REQUIRED_REASON, setup_merge_refusal
from .website_views import SETUP_OWNER_APPROVAL_MODULE, setup_approve_outcome_unknown, setup_approve_rejected

SOURCE, HEAD, REVISION = "a" * 40, "3" * 40, "d" * 64
LOST_ANSWERS = {
    "timeout": {"status": "action_pending", "action": "approve", "error": "Read timed out.",
                "content_factory_transport_error": True, "retryable": True},
    "bad gateway": {"error": "Content Factory returned 502.", "content_factory_status_code": 502, "retryable": True},
    "gateway timeout": {"error": "Content Factory returned 504.", "content_factory_status_code": 504, "retryable": True},
    "server error after the pull request opened": {"error": "Content Factory returned 500.",
                                                   "content_factory_status_code": 500},
    "rate limited": {"error": "Content Factory returned 429.", "content_factory_status_code": 429},
}
REFUSALS = {
    "conflict": {"content_factory_status_code": 409, "error": "Preview changed."},
    "setup pull request failed": {"status": "setup_pr_create_failed", "error": "No branch."},
    "worker error": {"error": "Worker unavailable."},
    "never sent": {"status": "action_pending", "action": "approve", "error": "Connection timed out.",
                   "content_factory_transport_error": True, "content_factory_request_unsent": True},
}


class LostAnswerRuleTests(SimpleTestCase):
    def test_only_an_answer_that_never_arrived_is_unknown(self):
        for label, reply in LOST_ANSWERS.items():
            with self.subTest(label):
                self.assertTrue(setup_approve_outcome_unknown(reply))
                self.assertFalse(setup_approve_rejected(reply))
        for label, reply in REFUSALS.items():
            with self.subTest(label):
                self.assertFalse(setup_approve_outcome_unknown(reply))
                self.assertTrue(setup_approve_rejected(reply))
        accepted = {"status": "setup_pr_created", "pr_number": 7}
        self.assertFalse(setup_approve_outcome_unknown(accepted))
        self.assertFalse(setup_approve_rejected(accepted))
        # A pull request that could not be created is a refusal even when the transport also failed.
        self.assertTrue(setup_approve_rejected({"status": "setup_pr_create_failed", "content_factory_transport_error": True}))

    def test_a_required_review_github_enforced_reads_as_the_reviewer_reason(self):
        for message in ("At least 1 approving review is required by reviewers with write access.",
                        "Repository rule violations found\n\nAt least 1 approving review is required by reviewers with write access."):
            self.assertEqual(setup_merge_refusal(message), {"decision": "needs_user", "reason": REVIEW_REQUIRED_REASON})
        self.assertEqual(setup_merge_refusal("Required status check \"build\" is expected.")["decision"], "wait")
        self.assertEqual(setup_merge_refusal("Head branch was modified. Review and try the merge again."),
                         {"decision": "needs_user", "reason": "Head branch was modified. Review and try the merge again."})


@override_settings(**ALL_P1_FLAGS_ON, ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True, ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="")
class OwnerConsentTests(TestCase):
    def setUp(self):
        self.built = make_new_journey_org()
        self.built.connection, self.built.target = _connect(self.built.organization, self.built.config,
                                                            repo="example-new/website")
        self.site = self.built.connection
        self.site.repository_id = 55
        self.site.save(update_fields=["repository_id"])
        self.context = FounderCompanyContext(profile=self.built.company.profile, company=self.built.company,
                                             organization=self.built.organization)
        self.run = self.make_run()
        self.enterContext(patch("content_factory.website_connections.verify_repository_head"))

    def make_run(self, *, status="awaiting_approval", approval_state="approval_required"):
        scope = contract_for(self.site)
        run_id = f"setup-{self.built.organization.pk}-{ContentFactoryRun.objects.count()}"
        record = {"version": 1, "sample_content_version": 1, "kind": "exact", "revision": REVISION, "run_id": run_id,
            **{name: scope[name] for name in ("website_connection_id", "connection_generation", "repository_id", "github_repo")},
            "source_sha": SOURCE, "candidate_sha": HEAD, "integration_verified": True,
            "directory": {"route": "/articles", "desktop": {"artifact_id": "1" * 64, "sha256": "a" * 64},
                          "mobile": {"artifact_id": "2" * 64, "sha256": "b" * 64}},
            "example": {"route": "/articles/a", "desktop": {"artifact_id": "3" * 64, "sha256": "c" * 64},
                        "mobile": {"artifact_id": "4" * 64, "sha256": "d" * 64}}}
        return ContentFactoryRun.objects.create(
            run_id=run_id, workflow="article_system_setup", domain=self.built.organization.domain,
            organization=self.built.organization, github_repo=self.site.github_repo, status=status,
            current_step="await_review", approval_state=approval_state,
            run_request={**scope, "expected_source_sha": SOURCE},
            result={visual.KEY: record, "setup_ladder": {"head_sha": HEAD}, "source_sha": SOURCE})

    def approve(self, run, reply, *, user=None, revision=REVISION):
        stub = MarkerWritingStub()
        with patch.dict(sys.modules, {SETUP_OWNER_APPROVAL_MODULE: stub}), \
             patch.object(views, "_call_content_factory_run_action", return_value=dict(reply)) as remote, \
             patch.object(views, "_attempt_setup_publish_merge") as merge, \
             patch.object(views, "_serialize_run", side_effect=deterministic_run):
            response = views.control_article_run(user=user or self.built.owner, context=self.context, run=run,
                action="approve", data={"merge": "auto", "setup_preview_revision": revision})
        return response, remote, merge

    def publish(self, run, *, user=None, data=None, outcome=None):
        with patch.dict(sys.modules, {SETUP_OWNER_APPROVAL_MODULE: MarkerWritingStub()}), \
             patch.object(views, "_attempt_setup_publish_merge",
                          return_value=outcome or {"outcome": "merged", "run": run}) as merge, \
             patch.object(views, "_serialize_run", side_effect=deterministic_run):
            response = views.control_article_run(user=user or self.built.owner, context=self.context, run=run,
                action="merge-setup-pr", data=data if data is not None else {"setup_preview_revision": REVISION})
        return response, merge

    def stored(self, run):
        return ContentFactoryRun.objects.get(pk=run.pk)

    def test_the_fixture_is_a_preview_the_owner_can_approve(self):
        self.assertTrue(visual.required(self.run))
        self.assertFalse(visual.merge_allowed(self.run))
        self.assertEqual(visual.require_reviewed_revision(self.run, self.built.organization, REVISION)["candidate_sha"], HEAD)

    def test_a_lost_answer_keeps_the_approval_the_click_and_says_in_progress(self):
        for label, reply in LOST_ANSWERS.items():
            with self.subTest(label):
                run = self.make_run()
                response, remote, merge = self.approve(run, reply)
                self.assertEqual(response.status_code, 202, response.data)
                self.assertIs(response.data["approvalPending"], True)
                self.assertEqual(self.stored(run).result[visual.APPROVED], REVISION)
                self.assertTrue(visual.merge_allowed(self.stored(run)))
                self.assertEqual(read_marker(self.built.organization)["setupApproval"]["runId"], run.run_id)
                merge.assert_not_called()

    def test_the_approve_waits_long_enough_and_marks_its_transport_errors_pending(self):
        _response, remote, _merge = self.approve(self.run, LOST_ANSWERS["timeout"])
        self.assertEqual(remote.call_args.kwargs["timeout"], (3, 45))
        self.assertIs(remote.call_args.kwargs["transport_errors_are_pending"], True)

    def test_the_approval_is_saved_before_content_factory_is_called(self):
        seen = []

        def content_factory(**kwargs):
            seen.append(self.stored(self.run).result.get(visual.APPROVED))
            return dict(LOST_ANSWERS["timeout"])

        with patch.dict(sys.modules, {SETUP_OWNER_APPROVAL_MODULE: MarkerWritingStub()}), \
             patch.object(views, "_call_content_factory_run_action", side_effect=content_factory), \
             patch.object(views, "_serialize_run", side_effect=deterministic_run):
            views.control_article_run(user=self.built.owner, context=self.context, run=self.run, action="approve",
                data={"merge": "auto", "setup_preview_revision": REVISION})
        self.assertEqual(seen, [REVISION])

    def test_a_refused_approve_takes_back_the_approval_and_the_click(self):
        for label, reply in REFUSALS.items():
            with self.subTest(label):
                run = self.make_run()
                response, _remote, merge = self.approve(run, reply)
                self.assertGreaterEqual(response.status_code, 400, response.data)
                self.assertNotIn(visual.APPROVED, self.stored(run).result)
                self.assertFalse(visual.merge_allowed(self.stored(run)))
                self.assertIsNone(read_marker(self.built.organization)["setupApproval"])
                merge.assert_not_called()

    def test_a_refused_second_approve_keeps_an_earlier_approval_of_the_same_preview(self):
        self.approve(self.run, LOST_ANSWERS["timeout"])
        self.approve(self.stored(self.run), REFUSALS["conflict"])
        self.assertEqual(self.stored(self.run).result[visual.APPROVED], REVISION)

    def test_an_approve_of_another_preview_or_by_another_person_saves_nothing(self):
        response, remote, _merge = self.approve(self.run, LOST_ANSWERS["timeout"], revision="e" * 64)
        self.assertEqual((response.status_code, response.data["code"]), (409, "website_run_changed"))
        remote.assert_not_called()
        stranger = get_user_model().objects.create_user(email="not-the-owner@synthetic.example.test")
        response, remote, _merge = self.approve(self.run, LOST_ANSWERS["timeout"], user=stranger)
        self.assertEqual(response.status_code, 403, response.data)
        remote.assert_not_called()
        self.assertNotIn(visual.APPROVED, self.stored(self.run).result)

    def test_publish_by_the_owner_on_the_current_preview_is_consent(self):
        # The state mlai.au was left in: approved, pull request open, no saved approval.
        run = self.make_run(status="completed", approval_state="approved")
        response, merge = self.publish(run)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.stored(run).result[visual.APPROVED], REVISION)
        self.assertTrue(visual.merge_allowed(self.stored(run)))
        merge.assert_called_once()
        self.assertIs(merge.call_args.kwargs["owner_consented"], True)

    def test_publish_on_a_preview_that_is_not_the_current_one_is_refused_with_its_reason(self):
        run = self.make_run(status="completed", approval_state="approved")
        response, merge = self.publish(run, data={"setup_preview_revision": "e" * 64})
        self.assertEqual((response.status_code, response.data["code"]), (409, "website_run_changed"))
        self.assertNotIn(visual.APPROVED, self.stored(run).result)
        merge.assert_not_called()

    def test_publish_after_the_website_moved_is_refused_with_its_reason(self):
        from .website_contract import WebsiteAuthorityError
        run = self.make_run(status="completed", approval_state="approved")
        with patch("content_factory.website_connections.verify_repository_head",
                   side_effect=WebsiteAuthorityError("website_source_changed", "The website changed.")):
            response, merge = self.publish(run)
        self.assertEqual((response.status_code, response.data["code"]), (409, "website_source_changed"))
        self.assertNotIn(visual.APPROVED, self.stored(run).result)
        merge.assert_not_called()

    def test_publish_by_someone_who_is_not_the_owner_is_never_consent(self):
        run = self.make_run(status="completed", approval_state="approved")
        stranger = get_user_model().objects.create_user(email="not-the-owner@synthetic.example.test")
        _response, merge = self.publish(run, user=stranger,
            outcome={"outcome": "error", "code": "website_owner_review_required", "detail": "Review it.", "run": run})
        self.assertNotIn(visual.APPROVED, self.stored(run).result)
        self.assertNotIn("owner_consented", merge.call_args.kwargs)

    def test_publish_without_a_preview_revision_keeps_the_saved_approval_rule(self):
        run = self.make_run(status="completed", approval_state="approved")
        response, merge = self.publish(run, data={},
            outcome={"outcome": "error", "code": "website_owner_review_required", "detail": "Review it.", "run": run})
        self.assertEqual((response.status_code, response.data["code"]), (409, "website_owner_review_required"))
        self.assertNotIn(visual.APPROVED, self.stored(run).result)
        merge.assert_called_once()

    def test_a_refused_publish_always_answers_with_a_reason_the_app_can_show(self):
        run = self.make_run(status="completed", approval_state="approved")
        for kind in ("manual_required", "checks_failed", "closed", "error", "no_pr"):
            with self.subTest(kind):
                response, _merge = self.publish(run, outcome={"outcome": kind, "detail": f"Because {kind}.", "run": run})
                self.assertGreaterEqual(response.status_code, 400)
                self.assertIn(f"Because {kind}.", response.data["detail"])

    def test_publish_never_replaces_a_saved_approval_of_another_preview(self):
        # The owner approved preview A; the preview on file is now B. Publish must not approve B for them.
        run = self.make_run(status="completed", approval_state="approved")
        run.result = {**run.result, visual.APPROVED: "e" * 64}
        run.save(update_fields=["result"])
        response, merge = self.publish(run,
            outcome={"outcome": "error", "code": "website_owner_review_required", "detail": "Review it.", "run": run})
        self.assertEqual((response.status_code, response.data["code"]), (409, "website_owner_review_required"))
        self.assertEqual(self.stored(run).result[visual.APPROVED], "e" * 64)
        self.assertFalse(visual.merge_allowed(self.stored(run)))

    def test_publish_on_a_setup_nobody_approved_is_never_consent(self):
        run = self.make_run()
        self.publish(run,
            outcome={"outcome": "error", "code": "website_owner_review_required", "detail": "Review it.", "run": run})
        self.assertNotIn(visual.APPROVED, self.stored(run).result)

    def test_a_publish_that_must_wait_says_what_it_is_waiting_for(self):
        run = self.make_run(status="completed", approval_state="approved")
        response, _merge = self.publish(run,
            outcome={"outcome": "waiting", "detail": "GitHub is still running the checks.", "run": run})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["setupPublishWaiting"], "GitHub is still running the checks.")
        response, _merge = self.publish(self.stored(run))
        self.assertNotIn("setupPublishWaiting", response.data)
