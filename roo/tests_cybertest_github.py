"""The scanner reuses the founder's existing GitHub connection (no database)."""
import hashlib
from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory

from integrations.services.github_app import GitHubAppTokenError
from roo import cybertest_entry_views as views
from roo import cybertest_github as github
from roo.cybertest_entry import EntryError

COMPANY = '10000000-0000-4000-8000-000000000001'
WORKSPACE = '20000000-0000-4000-8000-000000000001'
IDENTITY = dict(user_id='7', company_id=COMPANY, workspace_id=WORKSPACE, company_name='Acme')
SCOPED = {**IDENTITY, 'github_selection_key': 'cybertest:github:' + hashlib.sha256(('g' * 43).encode()).hexdigest()}
REPOS = [
    {'id': 11, 'full_name': 'acme/site', 'private': True, 'installationId': '501'},
    {'id': 12, 'full_name': 'Acme/API', 'private': False, 'installationId': '502'},
    {'id': None, 'full_name': 'acme/broken', 'installationId': '501'},
]


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class FounderGitHubConnectionTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.user = SimpleNamespace(pk=7)
        self.enterContext(patch.object(github, 'founder', return_value=self.user))
        self.found = github.inventory.Inventory(github_id="99", login="sam", repositories=REPOS)
        self.repos = self.enterContext(patch.object(github.inventory, 'saved', return_value=self.found))

    def test_founder_without_a_connection_keeps_the_scanner_connect_button(self):
        self.repos.return_value = github.inventory.Inventory().incomplete("sign_in")
        self.assertEqual(github.connection(SCOPED), {'connected': False})

    def test_unknown_github_identity_is_not_connected(self):
        self.found.github_id = ""
        self.assertEqual(github.connection(SCOPED), {'connected': False})

    def test_existing_connection_lists_repositories_without_installation_details(self):
        result = github.connection(SCOPED)
        self.assertEqual(result, {
            'connected': True, 'login': 'sam', 'github_user_id': '99',
            'repositories': [
                {'repository_id': '12', 'full_name': 'Acme/API', 'private': False},
                {'repository_id': '11', 'full_name': 'acme/site', 'private': True},
            ],
        })

    def test_read_token_is_read_only_and_scoped_to_one_listed_repository(self):
        github.connection(SCOPED)
        token = SimpleNamespace(token='ghs_read', expires_at=datetime(2026, 11, 21, 1, 0, tzinfo=dt_timezone.utc))
        with patch.object(github.github_app, 'create_installation_access_token', return_value=token) as mint:
            result = github.read_token(SCOPED, '11', 'ACME/site')
        self.assertEqual(result, {'token': 'ghs_read', 'expires_at': '2026-11-21T01:00:00+00:00'})
        mint.assert_called_once_with(installation_id='501', repository='acme/site', repository_id=11, permission_mode='read', use_cache=False, contents_only=True)

    def test_repository_outside_the_connection_or_mismatched_is_refused(self):
        github.connection(SCOPED)
        with patch.object(github.github_app, 'create_installation_access_token') as mint:
            for repository_id, name in [('13', 'acme/other'), ('11', 'acme/API'), ('x', 'acme/site'), (11, 'acme/site')]:
                with self.assertRaises(EntryError):
                    github.read_token(SCOPED, repository_id, name)
        mint.assert_not_called()

    def test_github_failure_is_a_retryable_error(self):
        github.connection(SCOPED)
        with patch.object(github.github_app, 'create_installation_access_token', side_effect=GitHubAppTokenError('down')):
            with self.assertRaises(EntryError) as raised:
                github.read_token(SCOPED, '11', 'acme/site')
        self.assertEqual(raised.exception.status, 503)

    def test_the_same_project_in_a_different_github_account_cannot_mint(self):
        github.connection(SCOPED)
        self.found.github_id = "100"
        with patch.object(github.github_app, "create_installation_access_token") as mint:
            with self.assertRaises(EntryError):
                github.read_token(SCOPED, "11", "acme/site")
            mint.assert_not_called()
        self.repos.assert_called_with(self.user, expected_id="99", read_only=True)

    def test_transfer_or_new_unlisted_project_needs_a_new_list(self):
        github.connection(SCOPED)
        self.found.repositories = [{**REPOS[0], "installationId": "changed"},
                                   {**REPOS[1], "id": 13, "full_name": "acme/new"}]
        with patch.object(github.github_app, "create_installation_access_token") as mint:
            for identifier, name in (("11", "acme/site"), ("13", "acme/new")):
                with self.assertRaises(EntryError):
                    github.read_token(SCOPED, identifier, name)
            mint.assert_not_called()
        self.assertNotIn("acme/site", str(cache.get(SCOPED["github_selection_key"] + ":projects")))

    def test_permission_loss_and_no_list_reject_before_issuance(self):
        with patch.object(github.github_app, "create_installation_access_token") as mint:
            with self.assertRaises(EntryError):
                github.read_token(SCOPED, "11", "acme/site")
            github.connection(SCOPED)
            self.found.repositories = []
            with self.assertRaises(EntryError):
                github.read_token(SCOPED, "11", "acme/site")
            mint.assert_not_called()


@override_settings(CYBERTEST_BILLING_API_KEY='k' * 32,
                   CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class GitHubViewTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = APIRequestFactory()

    def post(self, data, key='k' * 32):
        return views.GitHubView.as_view()(self.factory.post('/github/', data, format='json', HTTP_X_CYBERTEST_KEY=key))

    def test_requires_the_service_key_before_checking_the_grant(self):
        with patch.object(views, 'authority') as authority:
            self.assertEqual(self.post({'grant': 'g' * 43}, key='wrong').status_code, 403)
        authority.assert_not_called()

    def test_lists_or_mints_for_the_signed_in_founder_only(self):
        with patch.object(views, 'authority') as authority, \
                patch.object(github, 'connection', return_value={'connected': False}) as connection, \
                patch.object(github, 'read_token', return_value={'token': 't', 'expires_at': None}) as read:
            authority.return_value.inspect.return_value = IDENTITY
            self.assertEqual(self.post({'grant': 'g' * 43}).data, {'connected': False})
            response = self.post({'grant': 'g' * 43, 'repository_id': '11', 'repository': 'acme/site'})
        self.assertEqual(response.data, {'token': 't', 'expires_at': None})
        connection.assert_called_once_with(SCOPED)
        read.assert_called_once_with(SCOPED, '11', 'acme/site')

    def test_authority_lost_during_provider_call_returns_no_project_or_grant(self):
        with patch.object(views, "authority") as authority, patch.object(
                github, "connection", return_value={"login": "private-login"}):
            authority.return_value.inspect.side_effect = [IDENTITY, {**IDENTITY, "user_id": "changed"}]
            response = self.post({"grant": "g" * 43})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("private-login", str(response.data))

    def test_unexpected_fields_are_refused(self):
        with patch.object(views, 'authority') as authority:
            self.assertEqual(self.post({'grant': 'g' * 43, 'repository_id': '11'}).status_code, 400)
            self.assertEqual(self.post({'grant': 'g' * 43, 'extra': 1}).status_code, 400)
        authority.assert_not_called()
