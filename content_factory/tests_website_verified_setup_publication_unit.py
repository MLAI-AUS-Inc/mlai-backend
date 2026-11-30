"""Founder publication must keep the exact privately verified draft and branch."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from . import vibe_marketing_views as views
from . import website_verified_setup_publication as publication
from .website_connections import contract_for
from .website_contract import WebsiteAuthorityError
from .website_setup_preview import approval_effect, required


class HostedSetupPublicationTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(pk=1, is_active=True)
        self.site = SimpleNamespace(pk="site", organization=SimpleNamespace(domain="site.example"),
            organization_id=3, authorized_by_id=self.user.pk, generation=2, repository_id=4,
            github_repo="owner/site", configuration_version=5, app_root="", branch="main", state="connected")
        self.run = SimpleNamespace(run_id="original-recovered", organization_id=self.site.organization_id,
            github_repo=self.site.github_repo, workflow="article_system_setup",
            run_request={publication.CHILD: {"version": 1}}, result={})
        self.approved = publication.ApprovedPull("a" * 40, "b" * 40, 13, "articles-setup", "c" * 64)
        repository = {"id": self.site.repository_id, "full_name": self.site.github_repo}
        self.pull = {"html_url": "https://github.com/owner/site/pull/13", "number": 13, "node_id": "example-pr",
            "state": "open", "merged": False, "draft": True,
            "head": {"sha": self.approved.head, "ref": self.approved.head_branch, "repo": repository},
            "base": {"sha": self.approved.base, "ref": self.site.branch, "repo": repository}}

    def test_ordinary_background_sweep_cannot_mark_ready_or_merge_recovery(self):
        config = SimpleNamespace(website_connection=self.site)
        with patch.object(views, "_get_config", return_value=config),              patch.object(views, "_github_token_for_repo_operation") as token:
            result = views._attempt_setup_publish_merge_authorized.__wrapped__(
                run=self.run, context=SimpleNamespace(organization=self.site.organization), automatic=True)
        self.assertEqual(result["outcome"], "manual_required")
        token.assert_not_called()

    def test_draft_ready_change_rechecks_head_before_any_merge(self):
        changed = deepcopy(self.pull)
        changed["draft"] = False
        changed["head"]["sha"] = "d" * 40
        config = SimpleNamespace(website_connection=self.site, requires_review=False)
        checks = {"state": "success"}
        with patch.object(views, "_get_config", return_value=config),              patch.object(views, "_pull_request_number_from_run", return_value=13),              patch.object(views, "_github_token_for_repo_operation", return_value=("fixture-token", "fixture")),              patch.object(views, "_github_pull_checks_state_lenient", side_effect=[(self.pull, checks), (changed, checks)]),              patch.object(views, "_github_api_request") as github,              patch.object(publication, "require_current"),              patch.object(publication, "mark_ready") as mark,              patch("content_factory.website_setup_preview.merge_allowed", return_value=True),              patch("content_factory.website_connections.validate_setup_merge_source"):
            with self.assertRaisesMessage(WebsiteAuthorityError, "The pull request changed"):
                views._attempt_setup_publish_merge_authorized.__wrapped__(run=self.run,
                    context=SimpleNamespace(organization=self.site.organization), owner_publish=True,
                    hosted_publish=(self.approved, self.user))
        mark.assert_called_once()
        github.assert_not_called()

    def test_ready_pull_waits_without_mutation_when_required_checks_are_pending(self):
        ready = {**self.pull, "draft": False}
        config = SimpleNamespace(website_connection=self.site, requires_review=False)
        with patch.object(views, "_get_config", return_value=config),              patch.object(views, "_pull_request_number_from_run", return_value=13),              patch.object(views, "_github_token_for_repo_operation", return_value=("fixture-token", "fixture")),              patch.object(views, "_github_pull_checks_state_lenient", return_value=(ready, {"state": "pending"})),              patch.object(views, "_github_api_request") as github,              patch.object(publication, "require_current"),              patch.object(publication, "mark_ready") as mark,              patch.object(publication, "protection_decision", return_value=("wait", False)),              patch.object(publication, "persist_waiting") as waiting,              patch("content_factory.website_setup_preview.merge_allowed", return_value=True),              patch("content_factory.website_connections.validate_setup_merge_source"):
            result = views._attempt_setup_publish_merge_authorized.__wrapped__(run=self.run,
                context=SimpleNamespace(organization=self.site.organization), owner_publish=True,
                hosted_publish=(self.approved, self.user))
        self.assertEqual(result["outcome"], "waiting")
        waiting.assert_called_once_with(self.run, self.approved, self.user)
        mark.assert_not_called()
        github.assert_not_called()

    def test_exact_protected_ready_pull_uses_shared_sha_pinned_merge(self):
        ready = {**self.pull, "draft": False}
        config = SimpleNamespace(website_connection=self.site, requires_review=False)
        merged = {"merged": True, "sha": "d" * 40}
        repository = {"id": self.site.repository_id, "full_name": self.site.github_repo,
                      "default_branch": self.site.branch, "allow_merge_merge": True}
        with patch.object(views, "_get_config", return_value=config),              patch.object(views, "_pull_request_number_from_run", return_value=13),              patch.object(views, "_github_token_for_repo_operation", return_value=("fixture-token", "fixture")),              patch.object(views, "_github_pull_checks_state_lenient", return_value=(ready, {"state": "success"})),              patch.object(views, "_github_api_request", side_effect=[repository, ready, merged]) as github,              patch.object(views, "_apply_setup_merge_result", return_value=self.run) as project,              patch.object(publication, "require_current"),              patch.object(publication, "mark_ready") as mark,              patch.object(publication, "protection_decision", return_value=("merge", True)),              patch("content_factory.website_setup_merge_policy.setup_merge_policy", return_value={"decision": "merge"}) as policy,              patch("content_factory.website_setup_preview.merge_allowed", return_value=True),              patch("content_factory.website_connections.validate_setup_merge_source"),              patch("content_factory.website_connections.record_publish_merge_intent"):
            result = views._attempt_setup_publish_merge_authorized.__wrapped__(run=self.run,
                context=SimpleNamespace(organization=self.site.organization), owner_publish=True,
                hosted_publish=(self.approved, self.user))
        self.assertEqual(result["outcome"], "merged")
        self.assertTrue(policy.call_args.kwargs["reviews_satisfied"])
        mark.assert_not_called()
        self.assertEqual(github.call_args.args, ("PUT", "/repos/owner/site/pulls/13/merge"))
        self.assertEqual(github.call_args.kwargs["body"]["sha"], self.approved.head)
        self.assertEqual(github.call_args.kwargs["body"]["merge_method"], "merge")
        self.assertEqual(project.call_args.kwargs["merge_response"], merged)

    def test_protection_does_not_rely_on_credential_bypass(self):
        output = {"id": self.pull["node_id"], "headRefOid": self.approved.head,
                  "baseRefOid": self.approved.base, "isDraft": False}
        for transport, expected in (
            ({"mergeStateStatus": "BLOCKED", "reviewDecision": "REVIEW_REQUIRED"}, ("review", False)),
            ({"mergeStateStatus": "UNKNOWN", "reviewDecision": None}, ("wait", False)),
            ({"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}, ("merge", True)),
        ):
            with self.subTest(transport), patch.object(publication, "github_graphql",
                                                        return_value={"node": {**output, **transport}}):
                self.assertEqual(publication.protection_decision(self.approved, self.pull, token="fixture"), expected)

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=False)
    def test_hosted_descendant_has_its_own_exact_receipt_and_required_draft_approval(self):
        binding = {**contract_for(self.site), "expected_source_sha": self.approved.base,
            "operation_id": "new-operation", "operation_attempt": 1, "deletion_epoch": 0,
            "setup_review_candidate_v1": {"candidate_sha": "d" * 40, "visual_revision": "e" * 64,
                                           "draft_revision": "original-draft-revision"}}
        lineage = publication.descendant_markers(self.run, "new-child", binding, {})
        evidence = {**lineage[publication.LINEAGE], "source_sha": self.approved.base,
            "parent_candidate_sha": "d" * 40, "parent_visual_revision": "e" * 64,
            "parent_draft_revision": "original-draft-revision", "candidate_sha256": "a" * 64,
            "verified_candidate_sha256": "f" * 64, "verifier_receipt_sha256": "b" * 64, "capture_sha256": "d" * 64,
            "candidate_commit_sha": self.approved.head, "preview_revision": self.approved.revision}
        markers = publication.descendant_markers(self.run, "new-child", binding, {publication.REVISION: evidence})
        child = SimpleNamespace(workflow="article_system_setup", run_request=markers)
        self.assertTrue(required(child))
        self.assertEqual(approval_effect(child, self.site), "draft_pr")
        self.assertNotIn(publication.CHILD, markers)
        self.assertEqual(markers[publication.REVISION], evidence)
        forged = {**evidence, "operation_id": "old-operation"}
        refused = publication.descendant_markers(self.run, "new-child", binding, {publication.REVISION: forged})
        self.assertIn(publication.LINEAGE, refused)
        self.assertNotIn(publication.REVISION, refused)

    def test_current_founder_is_required_independently_of_workspace_membership(self):
        with patch.object(publication, "user_may_use_organization", return_value=True) as access:
            publication.require_actor(self.site, self.user)
            with self.assertRaises(WebsiteAuthorityError):
                publication.require_actor(self.site, SimpleNamespace(pk=99, is_active=True))
        access.assert_called_once_with(self.user, self.site.organization)

    def test_pending_receipt_cannot_grant_a_different_pull_request(self):
        change = {**self.pull, "draft": False}
        change["head"] = {**change["head"], "repo": {"id": 99, "full_name": "someone/else"}}
        with self.assertRaises(WebsiteAuthorityError):
            publication.verify_pull(self.site, self.approved, change)
        current = SimpleNamespace(receipt={publication.READY: {"pull": publication.ready_receipt(self.approved),
                                                                "status": publication.WAITING}})
        self.run.run_request.update(contract_for(self.site))
        with patch.object(publication, "validate_operation", return_value=current):
            self.assertEqual(publication.publication_state(self.site, self.run, self.approved), publication.WAITING)
            moved = publication.ApprovedPull(self.approved.base, "f" * 40, self.approved.number,
                                             self.approved.head_branch, self.approved.revision)
            self.assertEqual(publication.publication_state(self.site, self.run, moved), "")

    def test_latest_accepted_revision_is_selected_only_with_verified_lineage(self):
        self.run.result["component_feedback_latest_batch"] = {"status": "accepted", "revisionRunId": "descendant"}
        candidate = SimpleNamespace(run_id="descendant", run_request={publication.LINEAGE: {
            "source_run_id": self.run.run_id}}, result={})
        with patch.object(publication.ContentFactoryRun, "objects") as runs,              patch.object(publication, "receipt", return_value={"capture_sha256": "c" * 64}) as receipt:
            runs.filter.return_value.first.return_value = candidate
            self.assertIs(publication.latest_review_child(self.site, self.run), candidate)
            receipt.assert_called_once_with(self.site, candidate, merged=False)
            candidate.run_request[publication.LINEAGE]["source_run_id"] = "different-run"
            self.assertIs(publication.latest_review_child(self.site, self.run), self.run)

    def test_first_article_verifier_uses_only_exact_installed_recovery_target(self):
        from . import website_model_led_publication as article

        prior = SimpleNamespace(target_key="recipe-target", source_sha=self.approved.head,
            contract={"contract_digest": "fixture-digest", "verification": {"model_led_setup_merge": {
                "setup_run_id": self.run.run_id, "recipe_sha256": "fixture-artifact"}}})
        deployment = {"setup_run_id": self.run.run_id, "connection_generation": self.site.generation,
            "target_id": prior.target_key, "source_sha": prior.source_sha, "artifact_digest": "fixture-artifact"}
        with patch.object(article.ContentFactoryRun, "objects") as runs,              patch.object(article.model_led, "candidate_for", return_value={
                 "target_id": prior.target_key, "contract_digest": "fixture-digest"}),              patch.object(publication, "receipt", return_value={"capture_sha256": self.approved.revision}) as proof:
            runs.filter.return_value.first.return_value = self.run
            self.assertTrue(article._registered_recovery(self.site, prior, deployment))
            proof.assert_called_once_with(self.site, self.run, merged=True)
            self.assertFalse(article._registered_recovery(
                self.site, prior, {**deployment, "setup_run_id": "unrelated-run"}))
            self.assertFalse(article._registered_recovery(
                self.site, prior, {**deployment, "source_sha": "d" * 40}))

    def test_initial_recovery_keeps_distinct_candidate_digests_and_refuses_mismatched_echo(self):
        from unittest.mock import Mock

        marker = {"run_id": self.run.run_id, "original_run_id": "original-expired",
                  "verifier_receipt_sha256": "b" * 64}
        proof = {"candidate_sha256": "a" * 64, "verifier_receipt_sha256": marker["verifier_receipt_sha256"]}
        self.run.run_request = {**contract_for(self.site), publication.CHILD: marker,
                                "source_setup_run_id": marker["original_run_id"]}
        self.run.result = {"setup_ladder": {"tier": "agentic", "result_proof": {"candidate_sha256": "c" * 64}},
                           "article_system_setup": {"source_setup_run_id": marker["original_run_id"]}}
        operation = SimpleNamespace(action="workflow", payload={publication.CHILD: marker,
            "run_id": self.run.run_id, "workflow": self.run.workflow, "configuration_revision": self.site.configuration_version})
        claim = {"child": marker, "state": "review", "configuration_revision": self.site.configuration_version}
        self.site.operations = Mock()
        self.site.operations.filter.return_value.first.return_value = SimpleNamespace(receipt={publication.CLAIM: claim})
        with patch.object(publication, "validate_operation", return_value=operation),              patch.object(publication, "_snapshot", return_value=(None, None, None)),              patch.object(publication, "_verified", return_value=proof):
            self.assertEqual(publication.receipt(self.site, self.run),
                             {**proof, "verified_candidate_sha256": "c" * 64})
            self.run.result["hosted_setup_verified_candidate_sha256"] = "f" * 64
            self.assertEqual(publication.receipt(self.site, self.run), {})
            self.run.result["hosted_setup_verified_candidate_sha256"] = "c" * 64
            self.run.result["verifier_receipt_sha256"] = "f" * 64
            self.assertEqual(publication.receipt(self.site, self.run), {})
