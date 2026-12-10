"""Approve, a lost answer, then Publish, through the real backend code.

Only the network is fake: Content Factory (which times out, as it did for
mlai.au on 10 Dec 2026) and GitHub (an open pull request on an exact head).
Every gate in between runs for real: the owner's click, the saved approval,
the exact-preview check, the source fence, the merge policy and the merge.

Before this file, no test and no founder had ever taken a setup from
"Add to my website" to a merged pull request through the in-app Publish
button since the preview check was added (29 Nov 2026).
"""
import json
from unittest.mock import patch

import requests
from django.test import TestCase, override_settings

from founder_tools.services import FounderCompanyContext
from integrations.services import github_app
from workflow_runs.models import ContentFactoryRun

from . import vibe_marketing_views as views
from . import website_setup_preview as visual
from .founder_journey_testing import ALL_P1_FLAGS_ON, _connect, make_new_journey_org
from .tests_setup_owner_click_hooks import deterministic_run
from .website_connections import contract_for
from .website_setup_merge_policy import REVIEW_REQUIRED_REASON

SOURCE, HEAD, REVISION, MERGED = "a" * 40, "b" * 40, "d" * 64, "c" * 40
PR = 17


def _response(payload, code=200):
    result = requests.Response()
    result.status_code = code
    result._content = json.dumps(payload).encode()
    return result


class FakeGitHub:
    """One repository with one open setup pull request on HEAD."""

    def __init__(self, site):
        self.site = site
        repo = {"id": site.repository_id, "full_name": site.github_repo}
        self.pull = {"number": PR, "state": "open", "merged": False, "draft": False,
                     "html_url": f"https://github.com/{site.github_repo}/pull/{PR}",
                     "head": {"sha": HEAD, "ref": "cf/setup", "repo": repo},
                     "base": {"ref": site.branch or "main", "repo": repo}}
        self.rules = []
        self.merge_refusal = None
        self.merges = []

    def __call__(self, method, url, **kwargs):
        if url.endswith("/protection"):
            return _response({"message": "Resource not accessible by integration"}, 403)
        if "/rules/branches/" in url:
            return _response(self.rules)
        if method == "PUT" and url.endswith("/merge"):
            self.merges.append(kwargs.get("json") or {})
            if self.merge_refusal:
                return _response({"message": self.merge_refusal}, 405)
            self.pull.update(merged=True, state="closed", merge_commit_sha=MERGED)
            return _response({"merged": True, "sha": MERGED})
        if "/pulls/" in url:
            return _response(self.pull)
        if url.endswith("/status"):
            return _response({"total_count": 0, "state": "success"})
        if url.endswith("/check-runs"):
            return _response({"check_runs": []})
        if "/commits/" in url:
            return _response({"sha": SOURCE})
        return _response({"id": self.site.repository_id, "full_name": self.site.github_repo,
                           "default_branch": self.site.branch or "main"})


@override_settings(**ALL_P1_FLAGS_ON, ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True,
                   ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="")
class SetupPublishEndToEndTests(TestCase):
    def setUp(self):
        built = make_new_journey_org()
        built.connection, built.target = _connect(built.organization, built.config, repo="example-new/website")
        self.built = built
        self.site = built.connection
        self.site.repository_id = 55
        self.site.save(update_fields=["repository_id"])
        self.context = FounderCompanyContext(profile=built.company.profile, company=built.company,
                                             organization=built.organization)
        self.github = FakeGitHub(self.site)
        self.enterContext(patch("content_factory.website_connections.verify_repository_head", return_value=SOURCE))
        self.enterContext(patch.object(views, "_serialize_run", side_effect=deterministic_run))
        self.run = self.make_run()

    def make_run(self):
        scope = contract_for(self.site)
        run_id = f"setup-{self.built.organization.pk}-e2e"
        preview = {"version": 1, "sample_content_version": 1, "kind": "exact", "revision": REVISION,
            "run_id": run_id,
            **{name: scope[name] for name in ("website_connection_id", "connection_generation",
                                              "repository_id", "github_repo")},
            "source_sha": SOURCE, "candidate_sha": HEAD, "integration_verified": True,
            "directory": {"route": "/articles", "desktop": {"artifact_id": "1" * 64, "sha256": "a" * 64},
                          "mobile": {"artifact_id": "2" * 64, "sha256": "b" * 64}},
            "example": {"route": "/articles/a", "desktop": {"artifact_id": "3" * 64, "sha256": "c" * 64},
                        "mobile": {"artifact_id": "4" * 64, "sha256": "d" * 64}}}
        return ContentFactoryRun.objects.create(
            run_id=run_id, workflow="article_system_setup", domain=self.built.organization.domain,
            organization=self.built.organization, github_repo=self.site.github_repo,
            status="awaiting_approval", current_step="await_review", approval_state="approval_required",
            run_request={**scope, "expected_source_sha": SOURCE},
            result={visual.KEY: preview, "setup_ladder": {"head_sha": HEAD}, "source_sha": SOURCE})

    def stored(self):
        return ContentFactoryRun.objects.get(pk=self.run.pk)

    def network(self, *, content_factory):
        """Content Factory answers with ``content_factory``; GitHub is the fake."""
        token = github_app.GitHubInstallationToken("synthetic", None, "4", self.site.github_repo)
        return [
            patch.object(views.http_client, "post", side_effect=content_factory),
            patch.object(views.http_client, "get", side_effect=lambda url, **kw: self.github("GET", url, **kw)),
            patch.object(views.http_client, "request", side_effect=self.github),
            patch.object(github_app, "create_installation_access_token", return_value=token),
        ]

    def command(self, action, data, *, content_factory=None):
        def unreachable(*args, **kwargs):
            raise AssertionError(f"Content Factory was called during {action}")
        patches = self.network(content_factory=content_factory or unreachable)
        for item in patches:
            item.start()
        try:
            return views.control_article_run(user=self.built.owner, context=self.context, run=self.stored(),
                                             action=action, data=data)
        finally:
            for item in reversed(patches):
                item.stop()

    def content_factory_opened_the_pull_request(self):
        """What the run's next status read records once Content Factory finished."""
        run = self.stored()
        run.status, run.approval_state = "completed", "approved"
        setup = {"status": "pr_created", "setup_run_id": run.run_id, "source_sha": SOURCE,
                 "branch_commit_sha": HEAD, "resume_generation": 1, "pr_number": PR,
                 "pr_url": self.github.pull["html_url"]}
        run.result = {**run.result, "status": "setup_pr_created", "source_sha": SOURCE, "branch_commit_sha": HEAD,
            "resume_generation": 1, "pr_number": PR, "pr_url": self.github.pull["html_url"],
            "article_system_setup": setup,
            "live_preview": {"status": "running", "exactRender": True, "commitSha": HEAD},
            "directory_quality_gates": {"status": "passed", "local_build_skipped": False,
                **{key: True for key in ("dependency_validation", "static_policy", "local_build",
                                         "dom_slot_compliance", "publish_surface", "browser", "visual_style")}},
            "directory_quality_verification": {"status": "passed", "commit_sha": HEAD,
                "preview_identity": f"commit:{HEAD}", "resume_generation": 1, "task_id": "verification-1",
                "completed_at": "2026-12-10T05:15:09+00:00"}}
        run.save(update_fields=["status", "approval_state", "result"])

    def approve_with_a_lost_answer(self):
        def timed_out(*args, **kwargs):
            raise requests.ReadTimeout("Read timed out. (read timeout=45)")
        response = self.command("approve", {"merge": "auto", "setup_preview_revision": REVISION},
                                content_factory=timed_out)
        self.assertEqual(response.status_code, 202, response.data)
        self.assertIs(response.data["approvalPending"], True)
        self.assertEqual(self.stored().result[visual.APPROVED], REVISION)

    def publish(self, *, content_factory=None):
        return self.command("merge-setup-pr", {"setup_preview_revision": REVISION},
                            content_factory=content_factory)

    def test_approve_with_a_lost_answer_then_publish_merges_the_exact_head(self):
        self.approve_with_a_lost_answer()
        self.content_factory_opened_the_pull_request()
        response = self.publish()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([merge.get("sha") for merge in self.github.merges], [HEAD])
        setup = self.stored().result["article_system_setup"]
        self.assertEqual(setup.get("merge_status"), "merged", setup)

    def test_publish_recovers_a_setup_left_with_no_saved_approval(self):
        # mlai.au's state on 10 Dec 2026: approved, pull request open, approval never saved.
        self.content_factory_opened_the_pull_request()
        self.assertNotIn(visual.APPROVED, self.stored().result)
        response = self.publish()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([merge.get("sha") for merge in self.github.merges], [HEAD])
        self.assertEqual(self.stored().result[visual.APPROVED], REVISION)

    def test_a_review_rule_is_tried_and_github_refusal_names_the_reviewer(self):
        self.approve_with_a_lost_answer()
        self.content_factory_opened_the_pull_request()
        self.github.rules = [{"type": "pull_request", "parameters": {"required_approving_review_count": 1}}]
        self.github.merge_refusal = "At least 1 approving review is required by reviewers with write access."
        response = self.publish()
        self.assertEqual([merge.get("sha") for merge in self.github.merges], [HEAD])
        self.assertGreaterEqual(response.status_code, 400, response.data)
        self.assertIn(REVIEW_REQUIRED_REASON, response.data.get("detail", ""))

    def test_a_changed_pull_request_never_merges_and_says_it_is_being_checked(self):
        self.approve_with_a_lost_answer()
        self.content_factory_opened_the_pull_request()
        self.github.pull["head"]["sha"] = "e" * 40
        reverify = []

        def content_factory(url, **kwargs):
            # A changed head goes back to Content Factory to be checked again.
            reverify.append(url)
            return _response({"status": "queued"}, 202)
        response = self.publish(content_factory=content_factory)
        self.assertEqual(self.github.merges, [])
        self.assertEqual(len(reverify), 1)
        self.assertIn("/setup-pr/reverify", reverify[0])
        # The press is not silent: it says what it is waiting for.
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("Checking your changes", response.data["setupPublishWaiting"])
