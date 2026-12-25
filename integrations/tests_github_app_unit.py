"""The keys that our GitHub App makes for one repository."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from integrations.services import github_app

READ = {"contents": "read", "pull_requests": "read"}
WRITE = {"contents": "write", "pull_requests": "write"}


def answer(status, payload):
    return SimpleNamespace(status_code=status, json=lambda: payload)


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class OneRepositoryKeyTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        patch.object(github_app, "_github_app_jwt", return_value="synthetic-jwt").start()
        self.post = patch.object(github_app.http_requests, "post", return_value=self.key(READ)).start()
        self.addCleanup(patch.stopall)

    def key(self, permissions, token="synthetic-token"):
        return answer(201, {"token": token, "permissions": permissions,
                            "expires_at": (timezone.now() + timedelta(hours=1)).isoformat()})

    def mint(self, **changes):
        return github_app.create_installation_access_token(**{
            "installation_id": "45", "repository": "example/site", "repository_id": 123, "permission_mode": "read", **changes})

    def test_a_key_opens_the_repository_by_its_number_and_asks_for_no_more_than_it_needs(self):
        self.assertEqual(self.mint().token, "synthetic-token")
        self.assertEqual(self.post.call_args.args[0], "https://api.github.com/app/installations/45/access_tokens")
        self.assertEqual(self.post.call_args.kwargs["json"], {"repository_ids": [123], "permissions": READ})
        self.mint(repository_id=None)
        self.assertEqual(self.post.call_args.kwargs["json"], {"repositories": ["site"], "permissions": READ})

    def test_a_key_is_used_again_only_for_the_same_repository_and_the_same_rights(self):
        self.mint()
        self.mint()
        self.assertEqual(self.post.call_count, 1)
        self.mint(repository_id=456)
        self.assertEqual(self.post.call_count, 2)
        self.post.return_value = self.key(WRITE)
        self.mint(permission_mode="write")
        self.assertEqual(self.post.call_count, 3)
        self.mint(use_cache=False)
        self.assertEqual(self.post.call_count, 4)

    def test_a_saved_key_with_other_rights_is_never_handed_out(self):
        self.mint()
        saved = github_app._cache_key(installation_id="45", repository="example/site", permission_mode="read") + ":repository-id:123"
        kept = cache.get(saved)
        for permissions in (WRITE, {}, {"contents": "read"}, {**READ, "administration": "read"}):
            with self.subTest(permissions=permissions):
                cache.set(saved, {**kept, "github_token": "wrong", "permissions": permissions})
                self.assertEqual(self.mint().token, "synthetic-token")

    def test_what_is_no_repository_never_reaches_github(self):
        for changes in ({"installation_id": ""}, {"repository": "site"}, {"repository": ""},
                        {"repository_id": True}, {"repository_id": 0}, {"repository_id": "123"}):
            with self.subTest(changes=changes), self.assertRaises(github_app.GitHubAppTokenError):
                self.mint(**changes)
        self.post.assert_not_called()

    def test_a_refusal_carries_githubs_status_and_saves_nothing(self):
        for reply in (answer(404, {"message": "Not Found"}), answer(422, {}), answer(503, {})):
            self.post.return_value = reply
            with self.subTest(status=reply.status_code), self.assertRaises(github_app.GitHubAppTokenError) as raised:
                self.mint()
            self.assertEqual(raised.exception.status_code, reply.status_code)
            self.assertIn(reply.json().get("message", str(reply.status_code)), str(raised.exception))
        for payload in ([], {"token": ""}):
            self.post.return_value = answer(201, payload)
            with self.subTest(payload=payload), self.assertRaises(github_app.GitHubAppTokenError):
                self.mint()
        self.post.return_value = self.key(READ)
        self.assertEqual(self.mint().token, "synthetic-token")
