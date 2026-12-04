"""A recipe advances only after a publication with backend-owned mutation evidence."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from . import website_model_led_publication as publication
from .website_connections import contract_for


class ModelLedPublicationEvidenceTests(SimpleTestCase):
    def setUp(self):
        self.prior, self.head, self.merge = "a" * 40, "b" * 40, "c" * 40
        self.site = SimpleNamespace(pk="site-1", generation=3, repository_id=42, github_repo="demo/site",
            app_root="", branch="main", organization=SimpleNamespace(domain="example.test"), verified_sha=self.prior)
        scope = contract_for(self.site)
        self.run = SimpleNamespace(run_id="publish-1", status="completed",
            run_request={**scope, "expected_source_sha": self.prior, "deletion_epoch": 5},
            result={"merge_status": "merged", "merge_sha": self.merge,
                "publish_merge_intent": {**scope, "run_id": "publish-1", "pr_number": 19,
                    "head_sha": self.head, "head_branch": "article/reviewed", "base_branch": "main",
                    "source_sha": self.prior}})
        epoch = patch("content_factory.website_operations.deletion_epoch", return_value=5)
        epoch.start()
        self.addCleanup(epoch.stop)
        mutations = patch.object(publication.WebsiteRepositoryMutation.objects, "filter")
        self.mutation = mutations.start()
        self.addCleanup(mutations.stop)
        self.mutation.return_value.exists.return_value = True

    def test_exact_managed_merge_requires_the_applied_mutation(self):
        hint = publication._owned_receipt(self.site, self.run, self.merge)
        self.assertEqual(hint, {"prior_verified_sha": self.prior, "publish_run_id": "publish-1",
            "publish_pr_number": 19, "publish_head_sha": self.head, "publish_source_sha": self.prior,
            "publish_merge_sha": self.merge})
        self.mutation.assert_called_once_with(connection=self.site, generation=3, run_id="publish-1",
            status="applied", branch="article/reviewed", base_sha=self.prior, head_sha=self.head)
        self.mutation.return_value.exists.return_value = False
        self.assertIsNone(publication._owned_receipt(self.site, self.run, self.merge))

    def test_changed_merge_request_or_connection_cannot_extend_the_recipe(self):
        changes = (
            ("result", "merge_sha", "e" * 40),
            ("result", "merge_status", "not_merged"),
            ("run_request", "expected_source_sha", "e" * 40),
            ("run_request", "deletion_epoch", 4),
            ("run_request", "connection_generation", 2),
            ("run_request", "repository_id", 43),
        )
        for container, key, value in changes:
            with self.subTest(key=key):
                run = deepcopy(self.run)
                getattr(run, container)[key] = value
                self.assertIsNone(publication._owned_receipt(self.site, run, self.merge))
        self.mutation.assert_not_called()
