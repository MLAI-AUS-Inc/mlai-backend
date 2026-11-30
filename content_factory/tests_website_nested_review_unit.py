from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from .website_contract import WebsiteAuthorityError
from .website_nested_review import authorized_scope, scope_for, verify_repository


@override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True, ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="tthuynh.com.au")
class NestedReviewScopeTests(SimpleTestCase):
    def setUp(self):
        self.site = SimpleNamespace(organization=SimpleNamespace(domain="tthuynh.com.au"),
            github_repo="drsamdonegan/huynh-consulting", repository_id=1265229176,
            branch="main", app_root="huynh-site", state="connected")
        self.sha = "1" * 40

    def test_owner_dispatch_and_only_its_pinned_review_operation(self):
        scope = scope_for(self.site)
        self.assertEqual(scope, authorized_scope(self.site, "setup", None, "", dispatch=True))
        self.assertEqual({}, authorized_scope(self.site, "setup", None, self.sha))
        operation = SimpleNamespace(action="workflow", payload={"workflow": "article_system_setup",
            "expected_source_sha": self.sha, "nested_model_led_review": scope})
        self.assertEqual(scope, authorized_scope(self.site, "setup", operation, self.sha))
        self.assertEqual(scope, authorized_scope(self.site, "preview", operation, self.sha))
        for action in ("merge", "publish", "cleanup", "config_write"):
            self.assertEqual({}, authorized_scope(self.site, action, operation, self.sha))
        self.assertEqual({}, authorized_scope(self.site, "setup", operation, "2" * 40))
        operation.payload["workflow"] = "direct_generate"
        self.assertEqual({}, authorized_scope(self.site, "setup", operation, self.sha))

    def test_pilot_cannot_move_to_another_branch_folder_or_repository(self):
        for name, value in {"branch": "preview", "app_root": "site", "repository_id": 17,
                           "github_repo": "another-owner/huynh-consulting", "state": "paused"}.items():
            changed = SimpleNamespace(**{**vars(self.site), name: value})
            self.assertEqual({}, scope_for(changed))
        with self.settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS=""):
            self.assertEqual({}, scope_for(self.site))

    def test_provider_default_branch_must_still_match(self):
        metadata = {"id": self.site.repository_id, "full_name": self.site.github_repo,
                    "default_branch": "main", "archived": False}
        verify_repository(self.site, metadata)
        for field, value in {"default_branch": "release", "archived": True, "id": 12}.items():
            with self.assertRaises(WebsiteAuthorityError):
                verify_repository(self.site, {**metadata, field: value})
