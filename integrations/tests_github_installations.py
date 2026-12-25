from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from content_factory.models import OrganizationContentConfig
from integrations.models import GitHubInstallation
from integrations.services import github_installations as gh
from organizations.models import Organization

User = get_user_model()

REPOS_HB = [
    {"full_name": "HB-Vastu/internash-ai-builder", "name": "internash-ai-builder",
     "owner": {"login": "HB-Vastu", "type": "User"}, "private": True, "default_branch": "main"},
    {"full_name": "HB-Vastu/studynash", "name": "studynash",
     "owner": {"login": "HB-Vastu", "type": "User"}, "private": True, "default_branch": "main"},
    {"full_name": "HB-Vastu/coworkadelaide", "name": "coworkadelaide",
     "owner": {"login": "HB-Vastu", "type": "User"}, "private": True, "default_branch": "main"},
]
REPOS_ORG = [
    {"full_name": "acme-inc/site", "name": "site",
     "owner": {"login": "acme-inc", "type": "Organization"}, "private": True, "default_branch": "main", "id": 7},
]


def _fake_list_repos(installation_id):
    return {"144909617": REPOS_HB, "140000000": REPOS_ORG}.get(str(installation_id), [])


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
        self.assertEqual(GitHubInstallation.objects.filter(user=self.founder).count(), 1)

    def test_upsert_noop_without_user_or_installation(self):
        self.assertIsNone(gh.upsert_github_installation(user=None, installation_id="1"))
        self.assertIsNone(gh.upsert_github_installation(user=self.founder, installation_id=""))
        self.assertEqual(GitHubInstallation.objects.count(), 0)

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    @mock.patch.object(gh, "list_installation_repositories_via_app", side_effect=_fake_list_repos)
    def test_list_user_repos_unions_across_installations(self, _m_list, _m_cfg):
        gh.upsert_github_installation(user=self.founder, installation_id="144909617", account_login="HB-Vastu")
        gh.upsert_github_installation(user=self.founder, installation_id="140000000", account_login="acme-inc")
        repos = gh.list_user_repos(self.founder)
        names = sorted(r["fullName"] for r in repos)
        self.assertEqual(names, [
            "HB-Vastu/coworkadelaide", "HB-Vastu/internash-ai-builder",
            "HB-Vastu/studynash", "acme-inc/site",
        ])
        by_name = {r["fullName"]: r for r in repos}
        self.assertEqual(by_name["acme-inc/site"],
                         {"id": 7, "fullName": "acme-inc/site", "private": True, "installationId": "140000000"})
        self.assertIsNone(by_name["HB-Vastu/studynash"]["id"])

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=False)
    @mock.patch.object(gh, "list_installation_repositories_via_app")
    def test_without_our_app_s_key_nothing_is_listed_and_the_founder_s_own_key_is_never_tried(self, m_list, _m_cfg):
        gh.upsert_github_installation(user=self.founder, installation_id="144909617", account_login="HB-Vastu",
                                      user_token="tok-1")
        self.assertEqual(gh.list_user_repos(self.founder), [])
        m_list.assert_not_called()

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    @mock.patch.object(gh, "list_installation_repositories_via_app")
    def test_an_installation_that_github_refuses_never_hides_the_others(self, m_list, _m_cfg):
        def answer(installation_id):
            if installation_id == "144909617":
                raise gh.GitHubAppTokenError("gone")
            return REPOS_ORG
        m_list.side_effect = answer
        gh.upsert_github_installation(user=self.founder, installation_id="144909617", account_login="HB-Vastu")
        gh.upsert_github_installation(user=self.founder, installation_id="140000000", account_login="acme-inc")
        self.assertEqual([r["fullName"] for r in gh.list_user_repos(self.founder)], ["acme-inc/site"])

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    @mock.patch.object(gh, "list_installation_repositories_via_app", side_effect=_fake_list_repos)
    def test_cross_founder_isolation(self, _m_list, _m_cfg):
        gh.upsert_github_installation(user=self.founder, installation_id="144909617", account_login="HB-Vastu")
        self.assertEqual(gh.list_user_repos(self.other), [])
        self.assertEqual(gh.user_github_installations(self.other), [])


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
