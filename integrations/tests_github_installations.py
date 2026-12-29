from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from content_factory.models import OrganizationContentConfig
from integrations.models import GitHubInstallation
from integrations.services import github_installations as gh
from organizations.models import Organization

User = get_user_model()

class GitHubInstallationRegistryTests(TestCase):
    def setUp(self):
        self.founder = User.objects.create_user(email="founder@studynash.co", slack_id="U_FOUNDER")
        self.other = User.objects.create_user(email="other@example.com", slack_id="U_OTHER")

    def test_resolve_user_by_synthetic_and_slack(self):
        self.assertEqual(gh.resolve_user_for_actor_id(f"mlai_user:{self.founder.id}"), self.founder)
        self.assertEqual(gh.resolve_user_for_actor_id("U_FOUNDER"), self.founder)
        self.assertIsNone(gh.resolve_user_for_actor_id("U_NOPE"))
        self.assertIsNone(gh.resolve_user_for_actor_id(""))
        self.assertIsNone(gh.resolve_user_for_actor_id("mlai_user:not-an-int"))

    def test_upsert_creates_then_preserves_token_on_identity_update(self):
        inst = gh.upsert_github_installation(
            user=self.founder, installation_id="144909617",
            account_login="HB-Vastu", github_user_name="HB-Vastu",
            user_token="tok-1", refresh_token="ref-1",
        )
        self.assertIsNotNone(inst)
        self.assertEqual(inst.github_user_token_encrypted, "tok-1")

        # Identity-only re-auth (no token supplied) must NOT wipe the token.
        inst2 = gh.upsert_github_installation(
            user=self.founder, installation_id="144909617", account_login="HB-Vastu",
        )
        self.assertEqual(inst2.pk, inst.pk)
        self.assertEqual(inst2.github_user_token_encrypted, "tok-1")
        self.assertEqual(inst2.github_user_name, "HB-Vastu")
        self.assertEqual(GitHubInstallation.objects.filter(user=self.founder).count(), 1)

    def test_upsert_noop_without_user_or_installation(self):
        self.assertIsNone(gh.upsert_github_installation(user=None, installation_id="1"))
        self.assertIsNone(gh.upsert_github_installation(user=self.founder, installation_id=""))
        self.assertEqual(GitHubInstallation.objects.count(), 0)

    def test_user_only_intersection_without_private_name_leaks(self):
        from website_adapter.tests.support import GitHub
        provider = GitHub("founder")
        provider.repository("ada/site", 72, private=True, permissions={"pull": True})
        provider.repository("ada/outside", 73, private=True, permissions={})
        provider.also_in("456", "agency")
        provider.repository("agency/site", 74, at="456")
        gh.upsert_github_installation(user=self.founder, installation_id="123", github_user_name="founder", user_token="current")
        with provider:
            self.assertEqual([item["id"] for item in gh.list_user_repos(self.founder)], [72, 74])
            self.assertEqual(gh.list_user_repos(self.other), [])
            self.assertEqual(gh.user_github_installations(self.other), [])
        self.assertTrue(all(method == "GET" for method, _ in provider.asked))

    def test_auto_registry_update_cannot_make_a_missing_login_visible(self):
        gh.upsert_github_installation(user=self.founder, installation_id="123", account_login="other", user_token="current")
        with mock.patch("integrations.http_client.request") as request:
            self.assertEqual(gh.list_user_repos(self.founder), [])
            request.assert_not_called()

    def test_switch_identity_clears_stale_refresh_and_expiry(self):
        gh.upsert_github_installation(user=self.founder, installation_id="123", github_user_name="personal",
                                      user_token="personal-access", refresh_token="personal-refresh")
        changed = gh.upsert_github_installation(user=self.founder, installation_id="123", github_user_name="work",
                                                user_token="work-access")
        self.assertFalse(changed.github_refresh_token_encrypted)
        self.assertEqual(changed.github_user_name, "work")
        self.assertIsNone(changed.github_token_expires_at)


class GitHubInstallationBackfillMigrationTests(TestCase):
    """Exercise the 0022 data-migration backfill directly against ORM state."""

    def _run_backfill(self):
        import importlib
        from django.apps import apps as global_apps

        mod = importlib.import_module("integrations.migrations.0022_githubinstallation")
        mod.backfill_github_installations(global_apps, None)

    def test_backfill_dedupes_newest_token_wins(self):
        from datetime import timedelta
        from django.utils import timezone
        from integrations.models import UserIntegration

        founder = User.objects.create_user(email="f@x.co", slack_id="U_F")
        actor = f"mlai_user:{founder.id}"
        org = Organization.objects.create(name="Internash", domain="internash.co")
        older = timezone.now() + timedelta(hours=1)
        newer = timezone.now() + timedelta(hours=8)
        OrganizationContentConfig.objects.create(
            organization=org, connected_slack_user_id=actor,
            github_repo="HB-Vastu/internash-ai-builder", github_installation_id="144909617",
            github_token_encrypted="cfg-tok", github_token_expires_at=older, github_user_name="HB-Vastu",
        )
        UserIntegration.objects.create(
            slack_user_id=actor, github_installation_id="144909617",
            github_access_token="ui-tok", github_token_expires_at=newer, github_user_name="HB-Vastu",
        )
        self._run_backfill()
        rows = GitHubInstallation.objects.filter(user=founder, installation_id="144909617")
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().github_user_token_encrypted, "ui-tok")

    def test_backfill_skips_unresolvable_owner(self):
        org = Organization.objects.create(name="Ghost", domain="ghost.co")
        OrganizationContentConfig.objects.create(
            organization=org, connected_slack_user_id="U_NOBODY",
            github_repo="x/y", github_installation_id="555", github_token_encrypted="t",
        )
        self._run_backfill()
        self.assertFalse(GitHubInstallation.objects.filter(installation_id="555").exists())

    def test_backfill_is_idempotent(self):
        founder = User.objects.create_user(email="f2@x.co", slack_id="U_F2")
        org = Organization.objects.create(name="Org", domain="org2.co")
        OrganizationContentConfig.objects.create(
            organization=org, connected_slack_user_id=f"mlai_user:{founder.id}",
            github_repo="a/b", github_installation_id="777", github_token_encrypted="t",
        )
        self._run_backfill()
        self._run_backfill()
        self.assertEqual(GitHubInstallation.objects.filter(installation_id="777").count(), 1)
